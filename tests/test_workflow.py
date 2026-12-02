"""PDF 工作流测试使用模拟版面命令，不需要真实 PDF 引擎。"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
import reportlab
from reportlab.pdfgen import canvas

from paperlocale import __version__, cli
from paperlocale.contracts import segment_id, write_jsonl_atomic
from paperlocale.domains import load_domain_pack
from paperlocale.providers import (
    Segment,
    Translation,
    TranslationContext,
    TranslationProvider,
)
from paperlocale.workflow import (
    _layout_provenance,
    _normalized_pdf_text,
    _resolve_pdf2zh,
    accept_run,
    export_run_pdf,
    apply_text_repair,
    apply_vector_repair,
    collect_run,
    confirm_passthrough_run,
    confirm_reference_run,
    initialize_run,
    load_manifest,
    qa_run,
    render_run,
    restore_source_vectors,
    rollback_last_repair,
    run_to_qa,
    save_manifest,
    translate_run,
    validate_run,
)


class _Provider(TranslationProvider):
    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        return [Translation(segment.id, "土壤湿度为10 mm。") for segment in segments]


class _IdentityProvider(TranslationProvider):
    """模拟模型正确原样保留非正文，但因此触发全局中文门禁。"""

    def __init__(self) -> None:
        self.calls = 0

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        self.calls += 1
        return [Translation(segment.id, segment.source) for segment in segments]


class _SafetyProvider(TranslationProvider):
    """记录实际收到的片段，验证危险片段不会进入 Provider。"""

    def __init__(self) -> None:
        self.calls = 0
        self.sources: list[str] = []

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        self.calls += 1
        self.sources.extend(segment.source for segment in segments)
        return [Translation(segment.id, "土壤湿度为10 mm。") for segment in segments]


class _ProvenanceProvider(TranslationProvider):
    """使用显式 provenance 和映射译文模拟 Codex 断点续跑。"""

    def __init__(
        self,
        provenance: dict[str, object],
        translations: dict[str, str],
    ) -> None:
        self._provenance = provenance
        self._translations = translations

    def provenance(self) -> dict[str, object]:
        return dict(self._provenance)

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        return [
            Translation(segment.id, self._translations[segment.source])
            for segment in segments
        ]


class WorkflowTest(unittest.TestCase):
    def test_text_repair_normalizes_chinese_wraps_without_merging_numbers(self) -> None:
        """汉字间的换行不应阻止标题修复，但英文词和数字分隔不能被吞掉。"""

        self.assertEqual(_normalized_pdf_text("影响\n不断增强"), "影响不断增强")
        self.assertEqual(_normalized_pdf_text("使用\n、共享"), "使用、共享")
        self.assertEqual(_normalized_pdf_text("（H\n）"), "（H）")
        self.assertNotEqual(_normalized_pdf_text("10\n20"), "1020")
        self.assertNotEqual(_normalized_pdf_text("soil\nmoisture"), "soilmoisture")

    layout_provenance = {
        "executable": "/fake/pdf2zh_next",
        "pdf2zh_next_version": "2.9.0",
        "babeldoc_version": "0.6.2",
    }

    def _make_qa_ready_run(self, root: Path) -> tuple[Path, Path]:
        """建立一份哈希、路径和 QA 报告完全闭合的最小运行。"""

        source = root / "source.pdf"
        source.write_bytes(b"source")
        translated = root / "translated.pdf"
        translated.write_bytes(b"translated-before-qa")
        run_dir = root / "run"
        manifest = initialize_run(
            source_pdf=source,
            run_dir=run_dir,
            source_language="en",
            target_language="zh-CN",
        )
        self.assertEqual(manifest["paperlocale_version"], __version__)
        translated_hash = hashlib.sha256(translated.read_bytes()).hexdigest()
        report_path = run_dir / "qa" / "qa_report.json"
        report_path.parent.mkdir(parents=True)
        report_path.write_text(
            json.dumps(
                {
                    "source_pdf": str(source.resolve()),
                    "translated_pdf": str(translated.resolve()),
                    "source_sha256": manifest["source_sha256"],
                    "translated_sha256": translated_hash,
                    "errors": [],
                }
            ),
            encoding="utf-8",
        )
        manifest["status"] = "qa_generated"
        manifest["rendered_pdf"] = str(translated)
        manifest["rendered_sha256"] = translated_hash
        manifest["qa_report"] = str(report_path)
        save_manifest(run_dir, manifest)
        return run_dir, translated

    def test_export_uses_source_directory_and_is_repeatable(self) -> None:
        """默认交付位置取自原 PDF，重复命令不产生第二份或改变已验收内容。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            target = (root / "source.pdf").resolve().with_name(
                "source_translated_by_paperlocale.pdf"
            )
            self.assertEqual(export_run_pdf(run_dir), target)
            self.assertEqual(target.read_bytes(), translated.read_bytes())
            self.assertEqual(export_run_pdf(run_dir), target)
            manifest = load_manifest(run_dir)
            self.assertEqual(manifest["exported_pdf"], str(target))
            self.assertEqual(manifest["exported_sha256"], manifest["rendered_sha256"])

    def test_export_rejects_unowned_destination(self) -> None:
        """同名文件若不是当前运行导出的内容，绝不覆盖用户已有 PDF。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, _ = self._make_qa_ready_run(root)
            target = root / "source_translated_by_paperlocale.pdf"
            target.write_bytes(b"user-owned-pdf")
            with self.assertRaisesRegex(FileExistsError, "拒绝覆盖"):
                export_run_pdf(run_dir)
            self.assertEqual(target.read_bytes(), b"user-owned-pdf")

    def test_export_updates_only_its_previous_qa_bound_copy(self) -> None:
        """重新 QA 后可更新本运行旧导出，外部改动则仍被保护。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            target = export_run_pdf(run_dir)
            translated.write_bytes(b"translated-after-repair")
            manifest = load_manifest(run_dir)
            updated_hash = hashlib.sha256(translated.read_bytes()).hexdigest()
            manifest["rendered_sha256"] = updated_hash
            save_manifest(run_dir, manifest)
            report_path = Path(str(manifest["qa_report"]))
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["translated_sha256"] = updated_hash
            report_path.write_text(json.dumps(report), encoding="utf-8")
            self.assertEqual(export_run_pdf(run_dir), target)
            self.assertEqual(target.read_bytes(), b"translated-after-repair")
            target.write_bytes(b"externally-edited")
            with self.assertRaises(FileExistsError):
                export_run_pdf(run_dir)

    def test_custom_output_is_preserved_and_protects_source(self):
        """自定义目录可创建，续跑沿用路径；源文件、链接和无关文件不能覆盖。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            target = root / "中文 结果" / "译文.pdf"
            manifest = load_manifest(run_dir)
            manifest["output_pdf"] = str(target)
            save_manifest(run_dir, manifest)
            self.assertEqual(export_run_pdf(run_dir), target)
            self.assertEqual(target.read_bytes(), translated.read_bytes())
            self.assertEqual(export_run_pdf(run_dir), target)
            target.write_bytes(b"unrelated")
            with self.assertRaises(FileExistsError):
                export_run_pdf(run_dir)
            manifest["output_pdf"] = str(root / "source.pdf")
            save_manifest(run_dir, manifest)
            with self.assertRaisesRegex(ValueError, "源 PDF"):
                export_run_pdf(run_dir)
            link = root / "link.pdf"
            link.symlink_to(target)
            manifest["output_pdf"] = str(link)
            save_manifest(run_dir, manifest)
            with self.assertRaisesRegex(FileExistsError, "符号链接"):
                export_run_pdf(run_dir)

    def test_explicit_unchecked_export_does_not_claim_qa(self):
        """显式跳过 QA 只复制未检查候选，正常导出仍必须拒绝该状态。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            manifest = load_manifest(run_dir)
            manifest.update(status="rendered", output_pdf=str(root / "unchecked.pdf"))
            save_manifest(run_dir, manifest)
            with self.assertRaises(ValueError):
                export_run_pdf(run_dir)
            target = export_run_pdf(run_dir, require_qa=False)
            self.assertEqual(target.read_bytes(), translated.read_bytes())
            self.assertEqual(load_manifest(run_dir)["status"], "rendered")

    def _make_source_vector_repair_run(
        self,
        root: Path,
        *,
        dense_text: bool = False,
    ) -> tuple[Path, Path, Path]:
        """建立两页矢量差异及与当前候选哈希绑定的 QA 夹具。

        两页源 PDF 都比译文多一条线，但 QA 只允许第 1 页恢复。这样既能验证
        真正的路径重放，也能防止实现绕过 QA 页集合去扫描并修改第 2 页。
        """

        source = root / "source.pdf"
        translated = root / "translated.pdf"
        source_document = fitz.open()
        translated_document = fitz.open()
        try:
            for page_number in (1, 2):
                source_page = source_document.new_page()
                translated_page = translated_document.new_page()
                text = f"stable text page {page_number}"
                source_page.insert_text((50, 50), text)
                translated_page.insert_text((50, 50), text)
                if dense_text:
                    # 真实 QA 还会检查空白页；恢复集成测试需提供足够可见正文，
                    # 而非放宽空白阈值来掩盖夹具本身过于稀疏的问题。
                    body = "Scientific text for vector recovery validation.\n" * 24
                    source_page.insert_text((50, 180), body)
                    translated_page.insert_text((50, 180), body)
                source_page.draw_rect(
                    fitz.Rect(50, 80, 100, 100),
                    color=(0, 0, 0),
                )
                translated_page.draw_rect(
                    fitz.Rect(50, 80, 100, 100),
                    color=(0, 0, 0),
                )
                source_page.draw_line(
                    (50, 120),
                    (150, 120),
                    color=(1, 0, 0),
                )
            source_document.save(source)
            translated_document.save(translated)
        finally:
            translated_document.close()
            source_document.close()

        run_dir = root / "run"
        manifest = initialize_run(
            source_pdf=source,
            run_dir=run_dir,
            source_language="en",
            target_language="zh-CN",
        )
        translated_hash = hashlib.sha256(translated.read_bytes()).hexdigest()
        report_path = run_dir / "qa" / "qa_report.json"
        report_path.parent.mkdir(parents=True)
        report_path.write_text(
            json.dumps(
                {
                    "source_sha256": manifest["source_sha256"],
                    "translated_sha256": translated_hash,
                    "pages": [
                        {
                            "page": 1,
                            "source_vector_drawings": 2,
                            "translated_vector_drawings": 1,
                        },
                        {
                            "page": 2,
                            "source_vector_drawings": 1,
                            "translated_vector_drawings": 1,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        manifest["status"] = "qa_generated"
        manifest["rendered_pdf"] = str(translated.resolve())
        manifest["rendered_sha256"] = translated_hash
        manifest["qa_report"] = str(report_path.resolve())
        save_manifest(run_dir, manifest)
        return run_dir, translated, report_path

    def _make_repair_chain_run(
        self,
        root: Path,
    ) -> tuple[Path, Path, Path, Path]:
        """建立 before0 -> after1 -> after2 的两项可逆修复链。"""

        source = root / "source.pdf"
        source.write_bytes(b"source-pdf")
        rendered = root / "rendered.pdf"
        before_first = b"rendered-before-first-repair"
        after_first = b"rendered-after-first-repair"
        after_second = b"rendered-after-second-repair"
        rendered.write_bytes(after_second)

        run_dir = root / "run"
        manifest = initialize_run(
            source_pdf=source,
            run_dir=run_dir,
            source_language="en",
            target_language="zh-CN",
        )
        backup_dir = run_dir / "repair_backups"
        backup_dir.mkdir()
        first_backup = backup_dir / "before-first.pdf"
        second_backup = backup_dir / "before-second.pdf"
        first_backup.write_bytes(before_first)
        second_backup.write_bytes(after_first)

        before_first_hash = hashlib.sha256(before_first).hexdigest()
        after_first_hash = hashlib.sha256(after_first).hexdigest()
        after_second_hash = hashlib.sha256(after_second).hexdigest()
        manifest["repair_history"] = [
            {
                "type": "vector",
                "description": "first repair",
                "backup_pdf": str(first_backup.resolve()),
                "before_sha256": before_first_hash,
                "after_sha256": after_first_hash,
            },
            {
                "type": "text-overlay",
                "description": "second repair",
                "backup_pdf": str(second_backup.resolve()),
                "before_sha256": after_first_hash,
                "after_sha256": after_second_hash,
            },
        ]
        qa_report = run_dir / "qa" / "qa_report.json"
        qa_report.parent.mkdir(parents=True)
        qa_report.write_text(
            json.dumps(
                {
                    "translated_sha256": after_second_hash,
                    "visual_accepted": True,
                    "visual_reviewed_by": "reviewer",
                }
            ),
            encoding="utf-8",
        )
        manifest["status"] = "accepted"
        manifest["rendered_pdf"] = str(rendered.resolve())
        manifest["rendered_sha256"] = after_second_hash
        manifest["qa_report"] = str(qa_report.resolve())
        manifest["accepted_by"] = "reviewer"
        save_manifest(run_dir, manifest)
        return run_dir, rendered, second_backup, qa_report

    def _make_text_repair_run(
        self, root: Path
    ) -> tuple[Path, Path, tuple[float, float, float, float], Path]:
        """建立可审计修复夹具。

        夹具包含两处损坏图注、稳定相邻正文和完全不应变化的第二页。
        """

        source = root / "source.pdf"
        rendered = root / "rendered.pdf"
        for path in (source, rendered):
            document = canvas.Canvas(str(path))
            # 黑色标记位于待修复矩形右侧空白处，用于确认文字删除不会用白色填充
            # 遮盖同一矩形内原本可见的矢量对象。
            document.rect(470, 690, 10, 8, stroke=1, fill=1)
            document.drawString(40, 700, "FiguFigure 5 broken caption perio d")
            document.drawString(40, 660, "Stable outside text 10 mm")
            document.drawString(40, 620, "Second damaged caption")
            document.showPage()
            document.drawString(40, 700, "Second page unchanged")
            document.save()

        # 在非目标页嵌入另一套完整字体，回归验证本次修复只子集新字体，不能调用
        # Document.subset_fonts() 顺带重写既有字体程序。
        existing_font = Path(reportlab.__file__).parent / "fonts" / "VeraBI.ttf"
        opened = fitz.open(rendered)
        try:
            opened[1].insert_font(
                fontname="ExistingStableFont",
                fontfile=str(existing_font),
            )
            opened[1].insert_text(
                (40, 200),
                "Existing embedded font unchanged",
                fontname="ExistingStableFont",
                fontsize=10,
            )
            with_embedded_font = root / "rendered-with-embedded-font.pdf"
            opened.save(with_embedded_font, garbage=4, deflate=True)
        finally:
            opened.close()
        with_embedded_font.replace(rendered)

        opened = fitz.open(rendered)
        try:
            found = opened[0].search_for("FiguFigure 5 broken caption perio d")[0]
            rectangle = (35.0, found.y0 - 3, 500.0, found.y1 + 8)
        finally:
            opened.close()

        run_dir = root / "run"
        manifest = initialize_run(
            source_pdf=source,
            run_dir=run_dir,
            source_language="en",
            target_language="zh-CN",
        )
        manifest["status"] = "accepted"
        manifest["rendered_pdf"] = str(rendered.resolve())
        manifest["rendered_sha256"] = hashlib.sha256(rendered.read_bytes()).hexdigest()
        manifest["qa_report"] = str(root / "old-qa.json")
        manifest["accepted_by"] = "reviewer"
        save_manifest(run_dir, manifest)
        font_file = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
        return run_dir, rendered, rectangle, font_file

    def test_state_machine_reaches_rendered(self) -> None:
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = canvas.Canvas(str(source))
            document.drawString(40, 780, "Synthetic PDF without references")
            document.save()
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            self.assertEqual(load_manifest(run_dir)["status"], "initialized")

            def fake_collect(command: list[str], log_path: Path, timeout_seconds: int = 7200):
                manifest = load_manifest(run_dir)
                text = "Soil moisture was 10 mm."
                write_jsonl_atomic(
                    Path(str(manifest["segments_path"])),
                    [{"id": segment_id(text), "source": text}],
                )

            with (
                patch("paperlocale.workflow._invoke", side_effect=fake_collect),
                patch(
                    "paperlocale.workflow._layout_provenance",
                    return_value=self.layout_provenance,
                ),
            ):
                collect_run(run_dir, "/fake/pdf2zh_next")
            collected_manifest = load_manifest(run_dir)
            self.assertEqual(collected_manifest["status"], "collected")
            self.assertEqual(collected_manifest["layout_engine"], self.layout_provenance)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="test reviewer",
            )

            self.assertEqual(
                translate_run(run_dir=run_dir, provider=_Provider(), domain=domain),
                (0, 1),
            )
            translated_manifest = load_manifest(run_dir)
            self.assertEqual(
                translated_manifest["domain_pack"]["content_sha256"],
                domain.content_sha256,
            )
            self.assertEqual(translated_manifest["reference_policy"], "preserve")
            self.assertEqual(translated_manifest["reference_segment_count"], 0)
            self.assertTrue(translated_manifest["reference_map_sha256"])
            self.assertTrue(
                translated_manifest["translation_provider"]["provider"].endswith(
                    "test_workflow._Provider"
                )
            )
            validate_run(run_dir, domain)
            self.assertEqual(load_manifest(run_dir)["status"], "validated")

            def fake_render(command: list[str], log_path: Path, timeout_seconds: int = 7200):
                manifest = load_manifest(run_dir)
                output = Path(str(manifest["render_output_dir"]))
                output.mkdir(parents=True, exist_ok=True)
                with fitz.open() as document:
                    page = document.new_page()
                    page.insert_text((40, 50), "Translated text")
                    page.add_highlight_annot((39, 39, 110, 52))
                    page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(40, 40, 100, 52),
                                      "uri": "https://example.org/article"})
                    document.save(output / "translated.pdf")

            with (
                patch("paperlocale.workflow._invoke", side_effect=fake_render),
                patch(
                    "paperlocale.workflow._layout_provenance",
                    return_value=self.layout_provenance,
                ),
            ):
                result = render_run(run_dir, "/fake/pdf2zh_next")
            self.assertEqual(result.name, "translated.pdf")
            with fitz.open(result) as rendered:
                self.assertEqual(rendered[0].get_text().strip(), "Translated text")
                self.assertEqual([type_ for _, type_, _ in rendered[0].annot_xrefs()], [fitz.PDF_ANNOT_LINK])
                self.assertEqual(rendered[0].get_links()[0]["uri"], "https://example.org/article")
            rendered_manifest = load_manifest(run_dir)
            self.assertEqual(rendered_manifest["status"], "rendered")
            self.assertEqual(
                rendered_manifest["rendered_sha256"],
                hashlib.sha256(result.read_bytes()).hexdigest(),
            )

    def test_run_to_qa_advances_initialized_run_without_accepting(self) -> None:
        """默认仍停在人工边界；无人值守可自动生成完整候选 PDF。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = canvas.Canvas(str(source))
            # 真实 QA 会拒绝疑似空白页，因此夹具提供足够正文，而不是降低门禁。
            for row in range(24):
                document.drawString(
                    40,
                    780 - row * 24,
                    f"Synthetic paragraph {row + 1}: Soil moisture was 10 mm.",
                )
            document.save()
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )

            def fake_layout(
                command: list[str],
                log_path: Path,
                timeout_seconds: int = 7200,
            ) -> None:
                manifest = load_manifest(run_dir)
                bridge = command[command.index("--clitranslator-command") + 1]
                if " collect " in f" {bridge} ":
                    text = "Soil moisture was 10 mm."
                    write_jsonl_atomic(
                        Path(str(manifest["segments_path"])),
                        [{"id": segment_id(text), "source": text}],
                    )
                    return
                output = Path(str(manifest["render_output_dir"]))
                output.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, output / "translated.pdf")

            with (
                patch("paperlocale.workflow._invoke", side_effect=fake_layout),
                patch(
                    "paperlocale.workflow._layout_provenance",
                    return_value=self.layout_provenance,
                ),
            ):
                with self.assertRaisesRegex(ValueError, "参考文献映射尚未人工确认"):
                    run_to_qa(
                        run_dir=run_dir,
                        provider=_Provider(),
                        domain=domain,
                        pdf2zh_bin="/fake/pdf2zh_next",
                        dpi=72,
                    )
                manifest = run_to_qa(
                    run_dir=run_dir,
                    provider=_Provider(),
                    domain=domain,
                    pdf2zh_bin="/fake/pdf2zh_next",
                    dpi=72,
                    unattended=True,
                )
            self.assertEqual(manifest["status"], "qa_generated")
            self.assertEqual(manifest["execution_mode"], "unattended")
            self.assertEqual(manifest["unattended_reference_segment_count"], 0)
            self.assertNotIn("accepted_by", manifest)
            self.assertTrue(Path(str(manifest["qa_report"])).is_file())
            self.assertTrue(
                (Path(str(manifest["qa_output_dir"])) / "comparisons/page-001.png").is_file()
            )

    def test_unattended_run_preserves_deterministic_unsafe_segment(self) -> None:
        """无人值守只自动透传确定性安全清单，不把危险片段交给模型。"""

        domain = load_domain_pack("atmospheric-science")
        provider = _SafetyProvider()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = canvas.Canvas(str(source))
            for row in range(24):
                document.drawString(
                    40,
                    780 - row * 24,
                    f"Synthetic paragraph {row + 1}: visible body text.",
                )
            document.save()
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )

            def fake_layout(
                command: list[str],
                log_path: Path,
                timeout_seconds: int = 7200,
            ) -> None:
                manifest = load_manifest(run_dir)
                bridge = command[command.index("--clitranslator-command") + 1]
                if " collect " in f" {bridge} ":
                    # 该短 ASCII 对象不在页面可见文字中，必须由安全规则原样保留。
                    text = "XY"
                    write_jsonl_atomic(
                        Path(str(manifest["segments_path"])),
                        [{"id": segment_id(text), "source": text}],
                    )
                    return
                output = Path(str(manifest["render_output_dir"]))
                output.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, output / "translated.pdf")

            with (
                patch("paperlocale.workflow._invoke", side_effect=fake_layout),
                patch(
                    "paperlocale.workflow._layout_provenance",
                    return_value=self.layout_provenance,
                ),
            ):
                manifest = run_to_qa(
                    run_dir=run_dir,
                    provider=provider,
                    domain=domain,
                    pdf2zh_bin="/fake/pdf2zh_next",
                    dpi=72,
                    unattended=True,
                )

            self.assertEqual(manifest["status"], "qa_generated")
            self.assertEqual(manifest["unattended_passthrough_segment_count"], 1)
            self.assertEqual(provider.calls, 0)
            mapping = json.loads(
                (run_dir / "passthrough_map.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                mapping["entries"][0]["confirmed_by"],
                "paperlocale-unattended",
            )

    def test_collect_cannot_run_twice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"placeholder")
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            manifest = load_manifest(run_dir)
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            with self.assertRaisesRegex(ValueError, "initialized"):
                collect_run(run_dir, "/fake/pdf2zh_next")

    def test_source_change_is_rejected_before_collect(self) -> None:
        """源文件身份发生变化时，旧运行不得继续污染片段和译文。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"original")
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            source.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "发生变化"):
                collect_run(run_dir, "/fake/pdf2zh_next")

    def test_layout_cli_is_found_next_to_current_interpreter(self) -> None:
        """未激活 venv 时仍应找到由同一解释器安装的版面命令。"""

        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            interpreter = bin_dir / "python"
            interpreter.touch()
            layout_cli = bin_dir / "pdf2zh_next"
            layout_cli.touch()
            with (
                patch("paperlocale.workflow.shutil.which", return_value=None),
                patch("paperlocale.workflow.sys.executable", str(interpreter)),
            ):
                self.assertEqual(_resolve_pdf2zh(None), str(layout_cli))

    def test_managed_legacy_environment_precedes_path(self) -> None:
        """主环境未激活且 PATH 指向其他引擎时，优先使用安装器创建的兼容环境。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "legacy-layout" / "bin" / "pdf2zh_next"
            legacy.parent.mkdir(parents=True)
            legacy.touch(mode=0o755)
            with patch("paperlocale.workflow.sys.prefix", directory):
                self.assertEqual(_resolve_pdf2zh(None), str(legacy))
                self.assertEqual(_resolve_pdf2zh("/chosen/pdf2zh_next"), "/chosen/pdf2zh_next")

    def test_layout_version_probe_retries_one_cold_start_timeout(self) -> None:
        """干净安装的首次版本探测超时后，只重试一次并保留实际版本。"""

        successful_probe = subprocess.CompletedProcess(
            args=["/fake/pdf2zh_next", "--version"],
            returncode=0,
            stdout="pdf2zh-next version: 2.9.0\n",
            stderr="",
        )
        with (
            patch(
                "paperlocale.workflow.subprocess.run",
                side_effect=[
                    subprocess.TimeoutExpired(
                        cmd=["/fake/pdf2zh_next", "--version"],
                        timeout=60,
                    ),
                    successful_probe,
                    subprocess.CompletedProcess([], 0, stdout="0.6.2\n", stderr=""),
                ],
            ) as run_probe,
            patch(
                "paperlocale.workflow.shutil.which",
                return_value="/fake/pdf2zh_next",
            ),
        ):
            provenance = _layout_provenance("/fake/pdf2zh_next")

        self.assertEqual(run_probe.call_count, 3)
        self.assertEqual(run_probe.call_args.args[0][0], "/fake/python")
        self.assertEqual(provenance, self.layout_provenance)

    def test_domain_language_mismatch_is_rejected(self) -> None:
        """运行语言必须和领域包声明一致，不能静默套用错误提示。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"placeholder")
            run_dir = root / "run"
            initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="fr",
                target_language="zh-CN",
            )
            manifest = load_manifest(run_dir)
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            with self.assertRaisesRegex(ValueError, "领域包语言"):
                translate_run(run_dir=run_dir, provider=_Provider(), domain=domain)

    def test_partial_translation_keeps_run_in_collected_state(self) -> None:
        """批内部分成功只更新断点证据，不得推进为 translated。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            document.drawString(40, 780, "Synthetic PDF without references")
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            sources = ("Soil moisture was 10 mm.", "Air temperature was 20 °C.")
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [{"id": segment_id(text), "source": text} for text in sources],
            )
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="test reviewer",
            )

            with self.assertRaisesRegex(ValueError, "合格译文已保存"):
                translate_run(run_dir=run_dir, provider=_Provider(), domain=domain)

            failed_manifest = load_manifest(run_dir)
            self.assertEqual(failed_manifest["status"], "collected")
            self.assertEqual(failed_manifest["translation_count"], 1)
            self.assertTrue(Path(str(failed_manifest["rejected_translations"])).is_file())
            self.assertEqual(
                failed_manifest["domain_pack"]["content_sha256"],
                domain.content_sha256,
            )

    def test_codex_cli_version_change_resumes_and_records_history(self) -> None:
        """同模型与推理强度下只变更 CLI 版本时应续跑并留下证据。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            document.drawString(40, 780, "Soil moisture was 10 mm.")
            document.drawString(40, 750, "Air temperature was 20 °C.")
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            sources = (
                "Soil moisture was 10 mm.",
                "Air temperature was 20 °C.",
            )
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [{"id": segment_id(text), "source": text} for text in sources],
            )
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="reviewer",
            )
            write_jsonl_atomic(
                Path(str(manifest["translations_path"])),
                [
                    {
                        "id": segment_id(sources[0]),
                        "source": sources[0],
                        "target": "土壤湿度为10 mm。",
                    }
                ],
            )
            recorded = {
                "provider": "codex-local",
                "model": "gpt-5.6-sol",
                "reasoning_effort": "high",
                "codex_cli_version": "codex-cli 0.149.0-alpha.4.1",
            }
            current = {
                **recorded,
                "codex_cli_version": "codex-cli 0.150.0-alpha.8",
            }
            manifest["status"] = "collected"
            manifest["translation_count"] = 1
            manifest["translation_provider"] = recorded
            save_manifest(run_dir, manifest)

            result = translate_run(
                run_dir=run_dir,
                provider=_ProvenanceProvider(
                    current,
                    {sources[1]: "气温为20 °C。"},
                ),
                domain=domain,
            )

            self.assertEqual(result, (1, 1))
            translated_manifest = load_manifest(run_dir)
            self.assertEqual(translated_manifest["translation_provider"], recorded)
            history = translated_manifest["translation_provider_history"]
            self.assertEqual(
                [entry["translation_count_before"] for entry in history],
                [0, 1],
            )
            self.assertEqual(history[-1]["provenance"], current)

    def test_codex_model_change_still_rejects_resume(self) -> None:
        """CLI 兼容补丁不得放宽模型或推理强度身份。"""

        recorded = {
            "provider": "codex-local",
            "model": "gpt-5.6-sol",
            "reasoning_effort": "high",
            "codex_cli_version": "codex-cli 0.149.0-alpha.4.1",
        }
        current = {
            **recorded,
            "model": "different-model",
            "codex_cli_version": "codex-cli 0.150.0-alpha.8",
        }
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            text = "Soil moisture was 10 mm."
            document.drawString(40, 780, text)
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [{"id": segment_id(text), "source": text}],
            )
            manifest["status"] = "collected"
            manifest["translation_provider"] = recorded
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="reviewer",
            )

            with self.assertRaisesRegex(ValueError, "Provider 配置"):
                translate_run(
                    run_dir=run_dir,
                    provider=_ProvenanceProvider(
                        current,
                        {text: "土壤湿度为10 mm。"},
                    ),
                    domain=domain,
                )

    def test_validate_rejects_domain_changed_after_translation(self) -> None:
        """断点续跑不得把翻译时记录的领域包换成另一个同语言包。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"placeholder")
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            manifest["status"] = "translated"
            manifest["domain_pack"] = {"id": domain.pack_id, "version": domain.version}
            save_manifest(run_dir, manifest)

            changed_domain = replace(domain, pack_id="different-domain")
            with self.assertRaisesRegex(ValueError, "与翻译记录不一致"):
                validate_run(run_dir, changed_domain)

    def test_validate_rejects_reference_map_changed_after_translation(self) -> None:
        """人工确认映射一旦产生译文就必须由清单哈希锁定。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = canvas.Canvas(str(source))
            document.drawString(40, 780, "Synthetic PDF without references")
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            text = "Soil moisture was 10 mm."
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [{"id": segment_id(text), "source": text}],
            )
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="test reviewer",
            )
            translate_run(run_dir=run_dir, provider=_Provider(), domain=domain)

            map_path = run_dir / "reference_map.json"
            map_path.write_text(
                map_path.read_text(encoding="utf-8") + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "映射在翻译后发生变化"):
                validate_run(run_dir, domain)

    def test_partial_failure_can_be_confirmed_as_hash_bound_passthrough(self) -> None:
        """失败片段可经人工确认后透传，且不能绕过清单哈希改写映射。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            document.drawString(40, 780, "Synthetic PDF without references")
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            source = (
                "Alice Smith, Bob Jones, Carol White, David Brown, "
                "Edward Green, and Frances Black"
            )
            sid = segment_id(source)
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [{"id": sid, "source": source}],
            )
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="reviewer",
            )

            provider = _IdentityProvider()
            with self.assertRaisesRegex(ValueError, "未通过门禁"):
                translate_run(run_dir=run_dir, provider=provider, domain=domain)
            confirm_passthrough_run(
                run_dir,
                segment_ids=[sid],
                reason="作者姓名串没有可翻译正文",
                confirmed_by="reviewer",
            )
            self.assertEqual(
                translate_run(run_dir=run_dir, provider=provider, domain=domain),
                (0, 1),
            )
            self.assertEqual(provider.calls, 2)
            translated_manifest = load_manifest(run_dir)
            self.assertEqual(translated_manifest["schema_version"], 4)
            self.assertEqual(translated_manifest["passthrough_segment_count"], 1)
            self.assertTrue(translated_manifest["passthrough_map_sha256"])
            validate_run(run_dir, domain)

            map_path = run_dir / "passthrough_map.json"
            map_path.write_text(
                map_path.read_text(encoding="utf-8") + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "透传映射在翻译后发生变化"):
                validate_run(run_dir, domain)

    def test_split_token_review_blocks_provider_until_passthrough_confirmation(self) -> None:
        """碎词和不可见短文本必须先人工透传，普通正文才可调用模型。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            document.drawString(
                40,
                780,
                "Figure 5 Assessments of agricultural drought for the period",
            )
            normal = "Soil moisture was 10 mm."
            document.drawString(40, 740, normal)
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            split = "re 5 Assessments of agricultural drought for the perio"
            hidden = "Hello"
            rows = [
                {"id": segment_id(text), "source": text}
                for text in (split, hidden, normal)
            ]
            write_jsonl_atomic(Path(str(manifest["segments_path"])), rows)
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[],
                confirmed_by="reviewer",
            )

            provider = _SafetyProvider()
            with self.assertRaisesRegex(ValueError, "不可安全独立翻译"):
                translate_run(run_dir=run_dir, provider=provider, domain=domain)
            self.assertEqual(provider.calls, 0)
            confirm_passthrough_run(
                run_dir,
                segment_ids=[segment_id(split), segment_id(hidden)],
                reason="源 PDF 显示碎词边界或不可见短文本",
                confirmed_by="reviewer",
            )
            self.assertEqual(
                translate_run(run_dir=run_dir, provider=provider, domain=domain),
                (0, 3),
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.sources, [normal])
            translated = load_manifest(run_dir)
            self.assertEqual(translated["segment_safety_required_count"], 2)
            self.assertTrue(translated["segment_safety_summary_sha256"])
            validate_run(run_dir, domain)

    def test_reference_fragment_is_exempt_from_duplicate_safety_passthrough(self) -> None:
        """已确认 preserve 的参考文献碎片不能再被要求重复透传。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_pdf = root / "source.pdf"
            document = canvas.Canvas(str(source_pdf))
            document.drawString(40, 780, "Soil moisture was 10 mm.")
            document.showPage()
            document.drawString(40, 780, "References")
            document.drawString(40, 740, "Publisher note")
            document.save()
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source_pdf,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            body = "Soil moisture was 10 mm."
            reference_fragment = "blisher note"
            write_jsonl_atomic(
                Path(str(manifest["segments_path"])),
                [
                    {"id": segment_id(text), "source": text}
                    for text in (body, reference_fragment)
                ],
            )
            manifest["status"] = "collected"
            save_manifest(run_dir, manifest)
            confirm_reference_run(
                run_dir,
                additional_segment_ids=[segment_id(reference_fragment)],
                confirmed_by="reviewer",
            )

            provider = _SafetyProvider()
            self.assertEqual(
                translate_run(run_dir=run_dir, provider=provider, domain=domain),
                (0, 2),
            )
            self.assertEqual(provider.sources, [body])
            translated = load_manifest(run_dir)
            self.assertEqual(translated["segment_safety_required_count"], 0)
            self.assertEqual(translated["segment_safety_reference_exempt_count"], 1)
            validate_run(run_dir, domain)

    def test_validate_rejects_domain_content_changed_without_version_bump(self) -> None:
        """相同 id/version 不能掩盖提示词或术语表内容变化。"""

        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"placeholder")
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            manifest["status"] = "translated"
            manifest["domain_pack"] = {
                "id": domain.pack_id,
                "version": domain.version,
                "content_sha256": domain.content_sha256,
            }
            save_manifest(run_dir, manifest)

            changed_domain = replace(domain, content_sha256="0" * 64)
            with self.assertRaisesRegex(ValueError, "领域包内容"):
                validate_run(run_dir, changed_domain)

    def test_legacy_rendered_run_binds_hash_when_qa_is_regenerated(self) -> None:
        """v0.1.0 清单可以重新 QA，但不能跳过重新检查直接验收。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(b"source")
            translated = root / "translated.pdf"
            translated.write_bytes(b"translated")
            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            manifest["schema_version"] = 1
            manifest["status"] = "rendered"
            manifest["rendered_pdf"] = str(translated)
            manifest.pop("rendered_sha256", None)
            save_manifest(run_dir, manifest)
            report = {
                "source_pdf": str(source.resolve()),
                "translated_pdf": str(translated.resolve()),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "translated_sha256": hashlib.sha256(translated.read_bytes()).hexdigest(),
                "errors": [],
            }
            with patch("paperlocale.workflow.inspect_pdf_pair", return_value=report):
                qa_run(run_dir)
            upgraded = load_manifest(run_dir)
            self.assertEqual(upgraded["schema_version"], 4)
            self.assertEqual(upgraded["status"], "qa_generated")
            self.assertEqual(upgraded["rendered_sha256"], report["translated_sha256"])

    def test_qa_passes_only_current_bound_preservation_evidence(self) -> None:
        """QA适配层只传递当前文件及实际计划共同绑定的成功保护报告。"""
        from paperlocale.source_layout import verify_unchanged

        for mode, change in (('paragraph', None), ('preserved', None),
                             ('paragraph', 'stale_plan'), ('paragraph', 'stale_pdf'),
                             ('paragraph', 'missing_report')):
            with self.subTest(mode=mode, change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, translated = root/'source.pdf', root/'translated.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=200, height=200)
                    page.insert_text((20, 50), 'Bound preservation report')
                    document.save(source)
                shutil.copy2(source, translated)
                run_dir = root/'run'
                manifest = initialize_run(source_pdf=source, run_dir=run_dir,
                                          source_language='en', target_language='zh-CN')
                plan = run_dir/'layout_plan.json'
                plan.write_text('{"schema":2}', encoding='utf-8')
                plan_hash = hashlib.sha256(plan.read_bytes()).hexdigest()
                translated_hash = hashlib.sha256(translated.read_bytes()).hexdigest()
                preservation = verify_unchanged(source, translated, [])
                preservation.update(source_sha256=manifest['source_sha256'],
                    translated_sha256=translated_hash, layout_plan_sha256=plan_hash,
                    protected_region_count=0, fixed_ink_checks=[])
                preservation_path = run_dir/'preservation_report.json'
                preservation_path.write_text(json.dumps(preservation), encoding='utf-8')
                manifest.update(status='rendered', layout_mode=mode,
                    rendered_pdf=str(translated), rendered_sha256=translated_hash,
                    layout_plan=str(plan), layout_plan_sha256=plan_hash,
                    preservation_report=str(preservation_path))
                if change == 'stale_plan':
                    plan.write_text('{"schema":2,"changed":true}', encoding='utf-8')
                elif change == 'stale_pdf':
                    preservation['translated_sha256'] = 'stale'
                    preservation_path.write_text(json.dumps(preservation), encoding='utf-8')
                elif change == 'missing_report':
                    preservation_path.unlink()
                save_manifest(run_dir, manifest)
                report = {'source_sha256': manifest['source_sha256'],
                          'translated_sha256': translated_hash, 'errors': []}
                # 此处只mock QA适配器下游，文件/计划/保护报告绑定逻辑全部真实运行。
                with patch('paperlocale.workflow.inspect_pdf_pair', return_value=report) as inspect:
                    qa_run(run_dir)
                passed = inspect.call_args.kwargs['preservation_report']
                self.assertEqual(passed, preservation if change is None else None)

    def test_accept_rejects_rendered_pdf_changed_after_qa(self) -> None:
        """人工验收只能批准生成 QA 对照图时的确切候选 PDF。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            translated.write_bytes(b"translated-after-qa")
            with self.assertRaisesRegex(ValueError, "render 后发生变化"):
                accept_run(run_dir, reviewed_by="reviewer")

    def test_accept_records_review_for_unchanged_artifacts(self) -> None:
        """源文件、候选和报告一致时，人工验收应正常闭合。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, _ = self._make_qa_ready_run(Path(directory))
            accept_run(run_dir, reviewed_by="reviewer")
            manifest = load_manifest(run_dir)
            report = json.loads(
                Path(str(manifest["qa_report"])).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["status"], "accepted")
            self.assertEqual(manifest["accepted_by"], "reviewer")
            self.assertTrue(report["visual_accepted"])
            self.assertEqual(report["visual_reviewed_by"], "reviewer")

    def test_accept_cli_refuses_a_candidate_replaced_and_checked_since_review(self) -> None:
        """即使新候选已经通过机器检查，仍须复核者重新确认其内容。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            manifest = load_manifest(run_dir)
            reviewed_hash = str(manifest["rendered_sha256"])
            translated.write_bytes(b"another-candidate-with-new-qa")
            updated_hash = hashlib.sha256(translated.read_bytes()).hexdigest()
            manifest["rendered_sha256"] = updated_hash
            save_manifest(run_dir, manifest)
            report_path = Path(str(manifest["qa_report"]))
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["translated_sha256"] = updated_hash
            report_path.write_text(json.dumps(report), encoding="utf-8")
            output = root / "confirmed.pdf"
            args = cli.build_parser().parse_args([
                "accept", "--run-dir", str(run_dir), "--reviewed-by", "复核者",
                "--expected-rendered-sha256", reviewed_hash, "--output-pdf", str(output),
            ])
            with self.assertRaisesRegex(ValueError, "与复核者刚审阅的版本不同"):
                cli._execute(args)
            self.assertFalse(output.exists())
            self.assertEqual(load_manifest(run_dir), manifest)
            self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)

    def test_accept_cli_can_change_conflicting_output_without_rechecking_candidate(self) -> None:
        """确认同一份候选可重选导出位置，原目标和源文件均保留。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            manifest = load_manifest(run_dir)
            old = root / "source_translated_by_paperlocale.pdf"
            old.write_bytes(b"unrelated-pdf")
            args = ["accept", "--run-dir", str(run_dir), "--reviewed-by", "复核者",
                    "--expected-rendered-sha256", str(manifest["rendered_sha256"])]
            with self.assertRaises(FileExistsError):
                cli._execute(cli.build_parser().parse_args(args))
            self.assertEqual(load_manifest(run_dir), manifest)
            self.assertEqual(old.read_bytes(), b"unrelated-pdf")

            output = root / "复核 译文.pdf"
            with patch("builtins.print"):
                self.assertEqual(cli._execute(cli.build_parser().parse_args(
                    args + ["--output-pdf", str(output)])), 0)
            current = load_manifest(run_dir)
            self.assertEqual(current["status"], "accepted")
            self.assertEqual(current["accepted_by"], "复核者")
            self.assertEqual(current["output_pdf"], str(output))
            self.assertEqual(current["exported_pdf"], str(output))
            self.assertEqual(output.read_bytes(), translated.read_bytes())
            self.assertEqual(old.read_bytes(), b"unrelated-pdf")

    def test_accept_cli_checks_preservation_before_copying_candidate(self) -> None:
        """已通过的机器检查不能代替保版报告。报告过期时不能写入正式路径。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, _ = self._make_qa_ready_run(root)
            manifest = load_manifest(run_dir)
            manifest.update(layout_mode="paragraph", layout_plan_sha256="current-plan")
            save_manifest(run_dir, manifest)
            (run_dir / "preservation_report.json").write_text(json.dumps({
                "source_sha256": manifest["source_sha256"],
                "translated_sha256": manifest["rendered_sha256"],
                "layout_plan_sha256": "previous-plan",
            }), encoding="utf-8")
            output = root / "revise.pdf"
            args = cli.build_parser().parse_args([
                "accept", "--run-dir", str(run_dir), "--reviewed-by", "复核者",
                "--expected-rendered-sha256", manifest["rendered_sha256"], "--output-pdf", str(output),
            ])
            with self.assertRaisesRegex(ValueError, "源版面保护报告"):
                cli._execute(args)
            self.assertFalse(output.exists())
            self.assertEqual(load_manifest(run_dir), manifest)

    def test_export_cli_resolves_output_conflict_without_accepting_or_retranslating(self) -> None:
        """另存冲突后的同一份候选，仍须人工验收，原有输出与机器证据保留。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated = self._make_qa_ready_run(root)
            manifest = load_manifest(run_dir)
            qa_report = Path(manifest["qa_report"])
            report_before = qa_report.read_bytes()
            occupied = root / "existing.pdf"
            occupied.write_bytes(b"unrelated-pdf")
            diagnostic = run_dir / "error_report.json"
            diagnostic.write_text(json.dumps({"classification": {"code": "file.output_conflict"}}))
            base = ["export", "--run-dir", str(run_dir),
                    "--expected-rendered-sha256", manifest["rendered_sha256"], "--output-pdf"]
            with self.assertRaises(FileExistsError):
                cli._execute(cli.build_parser().parse_args(base + [str(occupied)]))
            self.assertTrue(diagnostic.exists())
            output = root / "重选的候选.pdf"
            with patch("builtins.print"):
                self.assertEqual(cli._execute(cli.build_parser().parse_args(base + [str(output)])), 0)
            current = load_manifest(run_dir)
            self.assertEqual(current["status"], "qa_generated")
            self.assertNotIn("accepted_by", current)
            self.assertEqual(current["exported_sha256"], manifest["rendered_sha256"])
            self.assertEqual(output.read_bytes(), translated.read_bytes())
            self.assertEqual(occupied.read_bytes(), b"unrelated-pdf")
            self.assertEqual(qa_report.read_bytes(), report_before)
            self.assertFalse(diagnostic.exists())

    def test_apply_vector_repair_records_history_and_resets_qa(self) -> None:
        """修复导入必须保留旧 PDF，并强制重新执行机器和人工 QA。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            rendered = root / "rendered.pdf"
            repaired = root / "repaired.pdf"

            for path, with_icon in ((source, False), (rendered, False), (repaired, True)):
                document = canvas.Canvas(str(path))
                document.drawString(40, 780, "Stable scientific text")
                if with_icon:
                    document.ellipse(420, 740, 432, 748, stroke=1, fill=0)
                document.save()

            run_dir = root / "run"
            manifest = initialize_run(
                source_pdf=source,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
            )
            manifest["status"] = "accepted"
            manifest["rendered_pdf"] = str(rendered.resolve())
            manifest["rendered_sha256"] = hashlib.sha256(rendered.read_bytes()).hexdigest()
            manifest["qa_report"] = str(root / "old-qa.json")
            manifest["accepted_by"] = "reviewer"
            save_manifest(run_dir, manifest)

            result = apply_vector_repair(
                run_dir,
                repaired_pdf=repaired,
                description="恢复首页链接矢量图标",
            )
            updated = load_manifest(run_dir)
            history = updated["repair_history"][0]
            self.assertEqual(result, rendered.resolve())
            self.assertEqual(updated["status"], "rendered")
            self.assertNotIn("qa_report", updated)
            self.assertNotIn("accepted_by", updated)
            self.assertEqual(history["type"], "vector")
            self.assertEqual(history["vector_changes"][0]["page"], 1)
            self.assertTrue(Path(history["backup_pdf"]).is_file())
            self.assertEqual(
                updated["rendered_sha256"],
                hashlib.sha256(rendered.read_bytes()).hexdigest(),
            )

    def test_restore_source_vectors_replays_only_missing_paths(self) -> None:
        """内置修复只处理 QA 明确报告矢量减少的页面。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, translated, _ = self._make_source_vector_repair_run(root)

            repaired = restore_source_vectors(
                run_dir,
                description="restore one missing source line",
            )

            self.assertEqual(repaired, translated.resolve())
            repaired_document = fitz.open(repaired)
            try:
                self.assertEqual(len(repaired_document[0].get_drawings()), 2)
                self.assertEqual(len(repaired_document[1].get_drawings()), 1)
                self.assertEqual(
                    repaired_document[0].get_text(),
                    "stable text page 1\n",
                )
                self.assertEqual(
                    repaired_document[1].get_text(),
                    "stable text page 2\n",
                )
            finally:
                repaired_document.close()
            repaired_manifest = load_manifest(run_dir)
            self.assertEqual(repaired_manifest["status"], "rendered")
            restoration = repaired_manifest["repair_history"][-1][
                "source_vector_restoration"
            ]
            self.assertEqual([item["page"] for item in restoration], [1])
            self.assertEqual(restoration[0]["restored_count"], 1)
            self.assertEqual(
                [
                    item["page"]
                    for item in repaired_manifest["repair_history"][-1][
                        "vector_changes"
                    ]
                ],
                [1],
            )

    def test_run_restores_vectors_by_default_and_can_resume(self) -> None:
        """真实 PDF 默认恢复，不重译、不重复修复；显式禁用时保留原候选。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, translated, _ = self._make_source_vector_repair_run(
                Path(directory), dense_text=True,
            )
            manifest = load_manifest(run_dir)
            manifest["status"] = "rendered"
            save_manifest(run_dir, manifest)
            before = translated.read_bytes()
            arguments = dict(
                run_dir=run_dir, provider=None,
                domain=load_domain_pack("atmospheric-science"), dpi=36,
            )
            with self.assertRaisesRegex(RuntimeError, "矢量绘图减少"):
                run_to_qa(**arguments, restore_vectors=False)
            self.assertEqual(translated.read_bytes(), before)
            result = run_to_qa(**arguments)
            self.assertEqual(result["status"], "qa_generated")
            self.assertEqual(len(result["repair_history"]), 1)
            self.assertEqual(Path(result["repair_history"][0]["backup_pdf"]).read_bytes(), before)
            report = json.loads(Path(result["qa_report"]).read_text())
            self.assertEqual(report["errors"], [])
            self.assertFalse(report["visual_accepted"])
            self.assertEqual(run_to_qa(**arguments, restore_vectors=True), result)

    def test_vector_recovery_stops_on_other_errors_and_after_one_attempt(self) -> None:
        """混合错误不修复；一次恢复后仍失败则立即抛出，不循环或自动验收。"""

        for extra_error in (None, "第1页图片减少"):
            with tempfile.TemporaryDirectory() as directory:
                run_dir, translated, report_path = self._make_source_vector_repair_run(Path(directory))
                report = json.loads(report_path.read_text())
                report["errors"] = ["第1页矢量绘图减少：source=2, translated=1"]
                if extra_error:
                    report["errors"].append(extra_error)
                before = translated.read_bytes()
                with (
                    patch("paperlocale.workflow.inspect_pdf_pair", return_value=report) as inspect,
                    patch("paperlocale.workflow.restore_source_vectors") as restore,
                    self.assertRaisesRegex(RuntimeError, "PDF 机器 QA 失败"),
                ):
                    qa_run(run_dir, restore_vectors=True)
                self.assertEqual(restore.call_count, 0 if extra_error else 1)
                self.assertEqual(inspect.call_count, 1 if extra_error else 2)
                self.assertEqual(translated.read_bytes(), before)

    def test_restore_source_vectors_binds_both_qa_hashes(self) -> None:
        """源或译文哈希任一不属于当前候选时都必须拒绝修复。"""

        for field, message in (
            ("source_sha256", "不属于当前源 PDF"),
            ("translated_sha256", "不属于当前译文 PDF"),
        ):
            with (
                self.subTest(field=field),
                tempfile.TemporaryDirectory() as directory,
            ):
                run_dir, translated, report_path = self._make_source_vector_repair_run(
                    Path(directory)
                )
                before = translated.read_bytes()
                report = json.loads(report_path.read_text(encoding="utf-8"))
                report[field] = "0" * 64
                report_path.write_text(json.dumps(report), encoding="utf-8")

                with self.assertRaisesRegex(ValueError, message):
                    restore_source_vectors(run_dir, description="must reject stale QA")

                self.assertEqual(translated.read_bytes(), before)
                self.assertNotIn("repair_history", load_manifest(run_dir))

    def test_restore_source_vectors_rejects_qa_without_loss_pages(self) -> None:
        """QA 没有 source > translated 页时不得生成无依据的矢量修复。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, translated, report_path = self._make_source_vector_repair_run(
                Path(directory)
            )
            before = translated.read_bytes()
            report = json.loads(report_path.read_text(encoding="utf-8"))
            for page in report["pages"]:
                page["translated_vector_drawings"] = page["source_vector_drawings"]
            report_path.write_text(json.dumps(report), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "没有报告矢量绘图减少页"):
                restore_source_vectors(run_dir, description="must reject empty gate")

            self.assertEqual(translated.read_bytes(), before)
            self.assertNotIn("repair_history", load_manifest(run_dir))
            self.assertEqual(list(run_dir.glob(".source-vector-repair-*.pdf")), [])

    def test_rollback_last_repair_restores_only_chain_tail(self) -> None:
        """回滚应逆向恢复末项备份、移动历史并解除旧 QA/accept 绑定。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, rendered, second_backup, qa_report = self._make_repair_chain_run(
                Path(directory)
            )
            original = load_manifest(run_dir)
            first_entry = original["repair_history"][0]
            last_entry = original["repair_history"][1]

            result = rollback_last_repair(
                run_dir,
                reason="remove audited second repair",
            )

            updated = load_manifest(run_dir)
            self.assertEqual(result, rendered.resolve())
            self.assertEqual(rendered.read_bytes(), second_backup.read_bytes())
            self.assertEqual(updated["status"], "rendered")
            self.assertEqual(
                updated["rendered_sha256"],
                last_entry["before_sha256"],
            )
            self.assertEqual(updated["repair_history"], [first_entry])
            rolled_back = updated["repair_rollback_history"][-1]
            self.assertEqual(
                rolled_back["before_sha256"],
                last_entry["before_sha256"],
            )
            self.assertEqual(
                rolled_back["after_sha256"],
                last_entry["after_sha256"],
            )
            self.assertEqual(
                rolled_back["rollback_reason"],
                "remove audited second repair",
            )
            self.assertIn("rolled_back_at", rolled_back)
            self.assertNotIn("qa_report", updated)
            self.assertNotIn("accepted_by", updated)
            # 旧 QA 是审计证据，只从当前清单解绑，不能随回滚一并删除。
            self.assertTrue(qa_report.is_file())
            self.assertTrue(json.loads(qa_report.read_text())["visual_accepted"])
            self.assertEqual(list(run_dir.glob(".rollback-current-*.pdf")), [])
            self.assertEqual(list(rendered.parent.glob("*.rollback.tmp")), [])

    def test_rollback_last_repair_requires_current_tail_after_hash(self) -> None:
        """当前 PDF 即使哈希自洽，也不能跳过修复链末项直接回滚前项。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, rendered, second_backup, _ = self._make_repair_chain_run(
                Path(directory)
            )
            rendered.write_bytes(second_backup.read_bytes())
            manifest = load_manifest(run_dir)
            manifest["rendered_sha256"] = hashlib.sha256(
                rendered.read_bytes()
            ).hexdigest()
            save_manifest(run_dir, manifest)

            with self.assertRaisesRegex(ValueError, "已不是最后一次修复的产物"):
                rollback_last_repair(run_dir, reason="must not skip chain tail")

            self.assertEqual(len(load_manifest(run_dir)["repair_history"]), 2)

    def test_rollback_last_repair_validates_backup_presence_and_hash(self) -> None:
        """链尾备份缺失或不等于 before 哈希时不得改写当前 PDF。"""

        for scenario in ("missing", "wrong-hash"):
            with (
                self.subTest(scenario=scenario),
                tempfile.TemporaryDirectory() as directory,
            ):
                run_dir, rendered, second_backup, _ = self._make_repair_chain_run(
                    Path(directory)
                )
                before = rendered.read_bytes()
                if scenario == "missing":
                    second_backup.unlink()
                else:
                    second_backup.write_bytes(b"not-the-bound-before-pdf")

                with self.assertRaisesRegex(
                    ValueError,
                    "备份不存在或哈希不一致",
                ):
                    rollback_last_repair(run_dir, reason="must reject invalid backup")

                self.assertEqual(rendered.read_bytes(), before)
                self.assertEqual(len(load_manifest(run_dir)["repair_history"]), 2)

    def test_apply_text_repair_subsets_font_and_resets_qa(self) -> None:
        """文字修复必须备份旧 PDF、子集字体并留下可追溯记录。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, rectangle, font_file = self._make_text_repair_run(root)
            before_hash = hashlib.sha256(rendered.read_bytes()).hexdigest()
            before_document = fitz.open(rendered)
            try:
                existing_font_hashes = sorted(
                    {
                        hashlib.sha256(
                            before_document.extract_font(font[0])[-1]
                        ).hexdigest()
                        for font in before_document[1].get_fonts(full=True)
                        if before_document.extract_font(font[0])[-1]
                    }
                )
            finally:
                before_document.close()

            result = apply_text_repair(
                run_dir,
                page_number=1,
                rectangle=rectangle,
                replacement="Figure 5 corrected caption",
                font_file=font_file,
                font_size=10,
                description="修复跨对象碎裂图注",
            )

            updated = load_manifest(run_dir)
            history = updated["repair_history"][0]
            repaired = fitz.open(rendered)
            try:
                page_text = repaired[0].get_text()
                self.assertIn("Figure 5 corrected caption", page_text)
                self.assertNotIn("broken caption", page_text)
                marker = repaired[0].get_pixmap(
                    matrix=fitz.Matrix(2, 2),
                    alpha=False,
                ).pixel(
                    round(475 * 2),
                    round((repaired[0].rect.height - 694) * 2),
                )
                self.assertLess(
                    max(marker[:3]),
                    40,
                    "文字修复不得以白色 redaction 填充遮住目标矩形内的既有矢量",
                )
                self.assertEqual(
                    repaired[1].get_text().splitlines(),
                    [
                        "Second page unchanged",
                        "Existing embedded font unchanged",
                    ],
                )
                repaired_font_hashes = sorted(
                    {
                        hashlib.sha256(repaired.extract_font(font[0])[-1]).hexdigest()
                        for font in repaired[1].get_fonts(full=True)
                        if repaired.extract_font(font[0])[-1]
                    }
                )
                self.assertEqual(repaired_font_hashes, existing_font_hashes)
            finally:
                repaired.close()

            self.assertEqual(result, rendered.resolve())
            self.assertEqual(updated["status"], "rendered")
            self.assertNotIn("qa_report", updated)
            self.assertNotIn("accepted_by", updated)
            self.assertEqual(history["type"], "text-overlay")
            self.assertEqual(history["page"], 1)
            self.assertEqual(history["before_sha256"], before_hash)

            self.assertLess(
                history["font_program_bytes_after_subset"],
                history["font_program_bytes_before_subset"],
            )
            self.assertTrue(Path(history["backup_pdf"]).is_file())
            self.assertEqual(
                updated["rendered_sha256"],
                hashlib.sha256(rendered.read_bytes()).hexdigest(),
            )
            self.assertEqual(list(run_dir.glob(".text-repair-*.pdf")), [])

    def test_text_repair_allows_explicit_reflow_of_same_words(self) -> None:
        """内容不变但显式断行变化时，仍可完成有记录的版式修复。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir, rendered, rect, font = self._make_text_repair_run(Path(directory))
            replacement = "FiguFigure 5 broken\ncaption perio d"
            apply_text_repair(
                run_dir, page_number=1, rectangle=rect, replacement=replacement,
                font_file=font, font_size=8, description="明确重新断行",
            )
            with fitz.open(rendered) as document:
                self.assertEqual(document[0].get_textbox(fitz.Rect(rect)), replacement)

    def test_text_repair_fits_only_with_explicit_size_floor(self) -> None:
        """固定矩形内默认溢出不改PDF；授权字号下限后可成功并记录实际字号。"""
        with tempfile.TemporaryDirectory() as directory:
            run, rendered, rect, font = self._make_text_repair_run(Path(directory))
            text = "Figure 5 corrected caption " * 8
            before = rendered.read_bytes()
            with self.assertRaisesRegex(ValueError, "无法放入"):
                apply_text_repair(run, page_number=1, rectangle=rect, replacement=text,
                    font_file=font, font_size=12, description="预检失败")
            self.assertEqual(rendered.read_bytes(), before)
            apply_text_repair(run, page_number=1, rectangle=rect, replacement=text,
                font_file=font, font_size=12, min_font_size=6, description="显式授权下限")
            record = load_manifest(run)["repair_history"][-1]
            self.assertGreaterEqual(record["actual_font_size"], 6)
            self.assertLess(record["actual_font_size"], 12)
            self.assertEqual(record["requested_font_size"], 12)
            with fitz.open(rendered) as doc:
                self.assertEqual(_normalized_pdf_text(doc[0].get_textbox(fitz.Rect(rect))), _normalized_pdf_text(text))
                self.assertIn("Stable outside text 10 mm", doc[0].get_text())
                self.assertIn("Second page unchanged", doc[1].get_text())

    def test_cjk_repair_wrap_preserves_words_and_width(self) -> None:
        from paperlocale.workflow import _wrap_repair_text
        font = fitz.Font("china-s")
        text = "结果\n在全球所有 EEZs 中，物候变化与 NPP 极端事件对渔业有影响。" * 3
        wrapped = _wrap_repair_text(text, font, 8.2, 100)
        self.assertEqual(_normalized_pdf_text(text), _normalized_pdf_text(wrapped))
        self.assertIn("EEZs", wrapped)
        for line in wrapped.split("\n"):
            self.assertLessEqual(font.text_length(line, fontsize=8.2), 100)

    def test_apply_text_repair_single_line_uses_font_metrics(self) -> None:
        """浅矩形单行模式应按子集字体实际宽高写入，不触发换行。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, _rectangle, font_file = self._make_text_repair_run(root)
            document = fitz.open(rendered)
            try:
                found = document[0].search_for(
                    "FiguFigure 5 broken caption perio d"
                )[0]
                shallow = (35.0, found.y0, 300.0, found.y0 + 10.0)
            finally:
                document.close()

            apply_text_repair(
                run_dir,
                page_number=1,
                rectangle=shallow,
                replacement="Figure 5 corrected caption",
                font_file=font_file,
                font_size=7.0,
                description="single-line shallow repair",
                single_line=True,
            )

            repaired = fitz.open(rendered)
            try:
                self.assertIn("Figure 5 corrected caption", repaired[0].get_text())
                self.assertNotIn("broken caption", repaired[0].get_text())
            finally:
                repaired.close()
            history = load_manifest(run_dir)["repair_history"][-1]
            self.assertEqual(history["placement_mode"], "single-line")
            self.assertLessEqual(history["text_height"], shallow[3] - shallow[1])

    def test_apply_text_repair_can_remove_a_bound_fragment_without_font(self) -> None:
        """只删除模式必须严格限定矩形，且不嵌入空字体子集。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, rectangle, _font_file = self._make_text_repair_run(root)
            apply_text_repair(
                run_dir,
                page_number=1,
                rectangle=rectangle,
                replacement="",
                font_file=None,
                font_size=None,
                description="删除跨对象残留文字",
            )

            repaired = fitz.open(rendered)
            try:
                text = repaired[0].get_text()
            finally:
                repaired.close()
            history = load_manifest(run_dir)["repair_history"][0]
            self.assertNotIn("broken caption", text)
            self.assertIn("Stable outside text 10 mm", text)
            self.assertEqual(history["type"], "text-removal")
            self.assertIsNone(history["font_file"])
            self.assertEqual(history["font_program_bytes_after_subset"], 0)

    def test_apply_text_repair_uses_distinct_subsets_across_repairs(self) -> None:
        """同一字体的连续修复必须为新增字形建立不同资源，不能复用缺字子集。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, first_rectangle, font_file = self._make_text_repair_run(
                root
            )
            apply_text_repair(
                run_dir,
                page_number=1,
                rectangle=first_rectangle,
                replacement="Figure 5 corrected caption",
                font_file=font_file,
                font_size=10,
                description="第一次文字修复",
            )

            repaired = fitz.open(rendered)
            try:
                found = repaired[0].search_for("Second damaged caption")[0]
                second_rectangle = (35.0, found.y0 - 3, 500.0, found.y1 + 8)
            finally:
                repaired.close()
            apply_text_repair(
                run_dir,
                page_number=1,
                rectangle=second_rectangle,
                replacement="XYZ revised caption",
                font_file=font_file,
                font_size=10,
                description="第二次文字修复",
            )

            final_document = fitz.open(rendered)
            try:
                final_text = final_document[0].get_text()
            finally:
                final_document.close()
            history = load_manifest(run_dir)["repair_history"]
            self.assertIn("Figure 5 corrected caption", final_text)
            self.assertIn("XYZ revised caption", final_text)
            self.assertNotEqual(
                history[0]["font_resource_name"],
                history[1]["font_resource_name"],
            )

    def test_apply_text_repair_rejects_missing_glyph_without_mutation(self) -> None:
        """字体不含中文时必须在删除原文字前失败。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, rectangle, font_file = self._make_text_repair_run(root)
            before_bytes = rendered.read_bytes()

            with self.assertRaisesRegex(ValueError, "缺少 replacement 所需字形"):
                apply_text_repair(
                    run_dir,
                    page_number=1,
                    rectangle=rectangle,
                    replacement="图5 农业干旱评估",
                    font_file=font_file,
                    font_size=10,
                    description="测试缺字拒绝",
                )

            self.assertEqual(rendered.read_bytes(), before_bytes)
            self.assertEqual(load_manifest(run_dir)["status"], "accepted")
            self.assertFalse((run_dir / "repair_backups").exists())

    def test_apply_text_repair_rejects_overflow_without_mutation(self) -> None:
        """替换文字放不下时只报错，不得覆盖当前已验收 PDF。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, rectangle, font_file = self._make_text_repair_run(root)
            before_bytes = rendered.read_bytes()

            with self.assertRaisesRegex(ValueError, "无法放入 rect"):
                apply_text_repair(
                    run_dir,
                    page_number=1,
                    rectangle=rectangle,
                    replacement="corrected caption " * 200,
                    font_file=font_file,
                    font_size=10,
                    description="测试溢出拒绝",
                )

            self.assertEqual(rendered.read_bytes(), before_bytes)
            self.assertEqual(load_manifest(run_dir)["status"], "accepted")
            self.assertFalse((run_dir / "repair_backups").exists())

    def test_apply_text_repair_rejects_nonfinite_font_size(self) -> None:
        """NaN 或无穷字号不能穿过公开 Python API 进入 PDF 写入路径。"""

        for font_size in (math.nan, math.inf):
            with self.subTest(font_size=font_size):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    run_dir, rendered, rectangle, font_file = (
                        self._make_text_repair_run(root)
                    )
                    before_bytes = rendered.read_bytes()

                    with self.assertRaisesRegex(ValueError, "有限且大于 0"):
                        apply_text_repair(
                            run_dir,
                            page_number=1,
                            rectangle=rectangle,
                            replacement="Figure 5 corrected caption",
                            font_file=font_file,
                            font_size=font_size,
                            description="测试非法字号拒绝",
                        )

                    self.assertEqual(rendered.read_bytes(), before_bytes)
                    self.assertEqual(load_manifest(run_dir)["status"], "accepted")
                    self.assertFalse((run_dir / "repair_backups").exists())

    def test_apply_text_repair_rejects_existing_redaction(self) -> None:
        """页面已有 redaction 时不得顺带执行，以免删除无关内容。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir, rendered, rectangle, font_file = self._make_text_repair_run(root)
            document = fitz.open(rendered)
            document[0].add_redact_annot(fitz.Rect(35, 170, 90, 185))
            annotated = root / "annotated.pdf"
            document.save(annotated)
            document.close()
            annotated.replace(rendered)
            manifest = load_manifest(run_dir)
            manifest["rendered_sha256"] = hashlib.sha256(
                rendered.read_bytes()
            ).hexdigest()
            save_manifest(run_dir, manifest)
            before_bytes = rendered.read_bytes()

            with self.assertRaisesRegex(ValueError, "已有 redaction 标注"):
                apply_text_repair(
                    run_dir,
                    page_number=1,
                    rectangle=rectangle,
                    replacement="Figure 5 corrected caption",
                    font_file=font_file,
                    font_size=10,
                    description="测试既有标注拒绝",
                )

            self.assertEqual(rendered.read_bytes(), before_bytes)
            self.assertEqual(load_manifest(run_dir)["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
