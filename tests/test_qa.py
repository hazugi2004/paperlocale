"""使用项目自有合成 PDF 检查页数、尺寸、图片对象和逐页渲染。"""

from __future__ import annotations

import hashlib
import logging
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from PIL import Image
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfgen import canvas
from pypdf import PdfReader

from paperlocale.contracts import unexpected_placeholder_aliases
from paperlocale.qa import _extract_text, _image_counts, inspect_pdf_pair


def _build_pdf(
    path: Path,
    *,
    pagesize: tuple[float, float],
    label: str,
    image: Path,
    placeholder: str | None = None,
) -> None:
    """生成含不同版式、公式文本和图片对象的两页合成论文。"""

    width, height = pagesize
    document = canvas.Canvas(str(path), pagesize=pagesize)
    document.setFont("Helvetica-Bold", 14)
    document.drawString(40, height - 40, label)
    document.setFont("Helvetica", 8)
    for column in (40, width / 2 + 10):
        for row in range(12):
            document.drawString(column, height - 70 - row * 11, f"Column text {row + 1}: E = mc^2")
    table_x = 40
    table_y = height - 260
    for offset in (0, 50, 100, 150):
        document.line(table_x + offset, table_y, table_x + offset, table_y - 45)
    for offset in (0, 15, 30, 45):
        document.line(table_x, table_y - offset, table_x + 150, table_y - offset)
    document.drawImage(str(image), width - 140, 70, width=90, height=60)
    document.showPage()

    document.setFont("Helvetica-Bold", 16)
    document.drawString(40, height - 50, f"{label} - Figure Layout")
    document.setFont("Helvetica", 10)
    document.drawString(40, height - 85, "Second page uses a single-column composition.")
    document.drawString(40, height - 105, "Formula: F = ma")
    document.rect(40, height - 330, 220, 170)
    document.line(55, height - 300, 245, height - 190)
    document.line(55, height - 190, 245, height - 300)
    document.drawString(65, height - 350, "Vector diagram")
    document.drawImage(str(image), width - 220, height - 300, width=140, height=95)
    if placeholder is not None:
        document.drawString(40, height - 390, placeholder)
    document.showPage()
    document.save()


def _build_link_icon_pdf(path: Path, *, include_icons: bool) -> None:
    """生成含两个小型链接矢量图标的自有回归夹具。"""

    _width, height = A4
    document = canvas.Canvas(str(path), pagesize=A4)
    document.setFont("Helvetica", 9)
    for row in range(24):
        document.drawString(
            40,
            height - 50 - row * 22,
            f"Synthetic article paragraph {row + 1}: DOI and supplementary link.",
        )
    if include_icons:
        # 两个相邻椭圆模拟论文首页常见的链接图标，尺寸刻意保持很小。
        document.ellipse(420, height - 92, 432, height - 84, stroke=1, fill=0)
        document.ellipse(429, height - 92, 441, height - 84, stroke=1, fill=0)
    document.showPage()
    document.save()


class PdfQaTest(unittest.TestCase):
    def test_exact_native_move_never_hides_an_unrelated_drawing(self):
        """真实 PDF 落盘后核验跨页笔画，缺失和改样式仍被拒绝。"""
        from paperlocale.inline_vectors import select_strokes, remove_strokes, write_strokes, verify_strokes
        from paperlocale.source_watermarks import set_page_stream
        from paperlocale.vector_precision import restore_vector_precision

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.pdf'
            rule = b'q .458 w 70 160 m 85 160 l S Q\n'
            figure = b'q 2 w 30 40 130 60 re S Q\n'
            with fitz.open() as document:
                for number in range(2):
                    page = document.new_page(width=300, height=300)
                    for row in range(12):
                        page.insert_text((20, 20 + row * 10), f'Synthetic text {row}: native ink.', fontsize=8)
                    set_page_stream(page, page.read_contents() + figure + (rule if number == 0 else b''))
                document.save(source)
                strokes = select_strokes(document[0], [document[0].get_drawings()[1]])
                cleared, removal = remove_strokes(document.tobytes(), [{'page': 1, 'strokes': strokes}])
                self.assertEqual(len(removal), 1)

            for case in ('complete', 'missing_figure', 'changed_rule', 'unbound_report'):
                with self.subTest(case=case), fitz.open(stream=cleared, filetype='pdf') as document:
                    target = root / f'{case}.pdf'
                    shift = [20, -50]
                    write_strokes(document[1], strokes, shift)
                    declarations = verify_strokes(document[1], strokes, shift)
                    if case == 'missing_figure':
                        page = document[1]
                        self.assertIn(figure, page.read_contents())
                        set_page_stream(page, page.read_contents().replace(figure, b''))
                    if case == 'changed_rule':
                        stream = document[1].get_contents()[-1]
                        raw = document.xref_stream(stream)
                        self.assertIn(b'.458 w', raw)
                        document.update_stream(stream, raw.replace(b'.458 w', b'.6 w'))
                    document.save(target)
                    restore_vector_precision(source, target)
                    proof = {
                        'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                        'translated_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                        'dpi': 144, 'protected_region_count': 0, 'fixed_ink_checks': [],
                        'pages': [{'page': n, 'outside_pixels_equal': True} for n in (1, 2)],
                        'inline_checks': [{'source_page': 1, 'page': 2, 'shift': shift, 'strokes': declarations}],
                    }
                    if case == 'unbound_report':
                        proof['translated_sha256'] = '0' * 64
                    report = inspect_pdf_pair(source_pdf=source, translated_pdf=target,
                        output_dir=root/case, dpi=72, preservation_report=proof)
                    errors = report['errors']
                    if case == 'complete':
                        self.assertEqual(errors, [])
                        self.assertEqual([p['inline_vector_move_evidence']['adjusted_expected']
                                          for p in report['pages']], [1, 2])
                    elif case == 'missing_figure':
                        self.assertTrue(any('第2页矢量绘图减少' in error for error in errors))
                    elif case == 'changed_rule':
                        self.assertTrue(any('行内公式矢量核验失败' in error for error in errors))
                    else:
                        self.assertTrue(any('第1页矢量绘图减少' in error for error in errors))

    def test_shading_rasterization_is_not_counted_as_a_pdf_image(self):
        from reportlab.lib.colors import Color
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'gradient.pdf'
            document = canvas.Canvas(str(source), pagesize=(100,100))
            document.linearGradient(10,10,90,90,[Color(0,0,0),Color(1,1,1)])
            document.save()
            # 原生sh渐变会出现在MuPDF图像信息中，但内容流没有图片Do/BI。
            with fitz.open(source) as pdf:
                self.assertGreater(len(pdf[0].get_image_info()),0)
            self.assertEqual(_image_counts(source),[0])

    def test_cmap_warnings_are_counted_without_console_noise(self) -> None:
        """可恢复字体日志应进入报告计数，且调用后恢复原 logger 配置。"""

        logger = logging.getLogger("pypdf._cmap")
        original_handlers = list(logger.handlers)
        original_level = logger.level
        original_propagate = logger.propagate

        class _NoisyPage:
            def get_contents(self):
                return None

            def extract_text(self) -> str:
                logging.getLogger("pypdf._cmap").warning("recoverable cmap")
                return "译文"

        text, warning_count = _extract_text(_NoisyPage())
        self.assertEqual((text, warning_count), ("译文", 1))
        self.assertEqual(logger.handlers, original_handlers)
        self.assertEqual(logger.level, original_level)
        self.assertEqual(logger.propagate, original_propagate)

    def test_image_count_ignores_resource_only_soft_mask(self) -> None:
        """资源表额外挂载软蒙版的真实复现：清理资源不应误报图片减少。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "alpha.png"
            Image.new("RGBA", (30, 20), (30, 80, 150, 128)).save(image)
            source, clean = root / "source.pdf", root / "clean.pdf"
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_image((40, 40, 100, 80), filename=str(image))
                doc.save(clean)
                mask = page.get_images(full=True)[0][1]
                self.assertGreater(mask, 0)
                resource = int(doc.xref_get_key(page.xref, "Resources")[1].split()[0])
                doc.xref_set_key(resource, "XObject/UnusedMask", f"{mask} 0 R")
                doc.save(source)
            self.assertEqual(len(PdfReader(source).pages[0].images), 2)
            self.assertEqual(_image_counts(source), [1])
            self.assertEqual(_image_counts(clean), [1])
            with fitz.open(source) as a, fitz.open(clean) as b:
                self.assertEqual(a[0].get_pixmap().samples, b[0].get_pixmap().samples)

    def test_image_count_includes_repeated_placements_inside_form(self) -> None:
        """同一图片重复放置也需计数，避免资源数不变掩盖真实插图丢失。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "figure.png"
            Image.new("RGB", (30, 20), "steelblue").save(image)
            with fitz.open() as form, fitz.open() as doc:
                p = form.new_page()
                xref = p.insert_image((40, 40, 100, 80), filename=str(image))
                p.insert_image((40, 100, 100, 140), xref=xref)
                page = doc.new_page()
                page.show_pdf_page(page.rect, form, 0)
                doc.save(root / "source.pdf")
            self.assertEqual(_image_counts(root / "source.pdf"), [2])

    def test_matching_layout_generates_comparison(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "figure.png"
            Image.new("RGB", (120, 80), "steelblue").save(image)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _build_pdf(source, pagesize=A4, label="Source", image=image)
            _build_pdf(translated, pagesize=A4, label="Translated", image=image)
            report = inspect_pdf_pair(
                source_pdf=source,
                translated_pdf=translated,
                output_dir=root / "qa",
                dpi=72,
            )
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["source_pages"], 2)
            self.assertEqual(report["translated_pages"], 2)
            self.assertEqual(len(report["pages"]), 2)
            expected_box = (0.0, 0.0, float(A4[0]), float(A4[1]))
            for page in report["pages"]:
                for box_name in (
                    "source_media_box",
                    "translated_media_box",
                    "source_crop_box",
                    "translated_crop_box",
                ):
                    self.assertEqual(
                        tuple(round(value, 3) for value in page[box_name]),
                        tuple(round(value, 3) for value in expected_box),
                    )
                self.assertGreaterEqual(page["source_images"], 1)
                self.assertGreaterEqual(page["translated_images"], 1)
            self.assertEqual(
                report["source_sha256"],
                hashlib.sha256(source.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                report["translated_sha256"],
                hashlib.sha256(translated.read_bytes()).hexdigest(),
            )
            self.assertIn("F = ma", PdfReader(translated).pages[1].extract_text())
            for page_number in (1, 2):
                self.assertTrue(
                    (root / "qa" / "comparisons" / f"page-{page_number:03d}.png").is_file()
                )
            self.assertFalse(report["visual_inspection_required"])

    def test_placeholder_on_second_page_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "figure.png"
            Image.new("RGB", (120, 80), "steelblue").save(image)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _build_pdf(source, pagesize=A4, label="Source", image=image)
            _build_pdf(
                translated,
                pagesize=A4,
                label="Translated",
                image=image,
                placeholder="{v99}",
            )
            report = inspect_pdf_pair(
                source_pdf=source,
                translated_pdf=translated,
                output_dir=root / "qa",
                dpi=72,
            )
            self.assertTrue(any("第2页仍有内部占位符" in error for error in report["errors"]))
            self.assertTrue((root / "qa" / "comparisons" / "page-002.png").is_file())

    def test_invented_placeholder_in_pdf_does_not_confuse_literal_source_text(self):
        self.assertEqual(unexpected_placeholder_aliases(
            '{V8_PLACEHOLDER}', '｛ｖ８＿PLACEHOLDER｝ {v8_i} {v8+1} v8_PLACEHOLDER'), [])
        self.assertEqual(unexpected_placeholder_aliases(
            '{v8_PLACEHOLDER}', '{{v8_PLACEHOLDER}} { v 8 _ PLACEHOLDER }'),
            ['{v8_placeholder}'])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / 'figure.png'
            Image.new('RGB', (120, 80), 'steelblue').save(image)
            source = root / 'source.pdf'
            target = root / 'target.pdf'
            _build_pdf(source, pagesize=A4, label='Source', image=image, placeholder='{v4_PLACEHOLDER}')
            _build_pdf(target, pagesize=A4, label='Translated', image=image,
                       placeholder='{v4_PLACEHOLDER} {v8_PLACEHOLDER}')
            report = inspect_pdf_pair(source_pdf=source, translated_pdf=target, output_dir=root / 'qa', dpi=72)
            self.assertEqual([e for e in report['errors'] if '占位符' in e],
                             ["第2页仍有内部占位符：['{v8_placeholder}']"])

    def test_page_size_mismatch_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "figure.png"
            Image.new("RGB", (120, 80), "steelblue").save(image)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _build_pdf(source, pagesize=A4, label="Source", image=image)
            _build_pdf(translated, pagesize=letter, label="Translated", image=image)
            report = inspect_pdf_pair(
                source_pdf=source,
                translated_pdf=translated,
                output_dir=root / "qa",
                dpi=72,
            )
            self.assertTrue(any("MediaBox" in error for error in report["errors"]))

    def test_sparse_page_exemption_requires_identical_source_pixels(self) -> None:
        """参考文献尾页原样保留时放行，删字或移动后仍报空白。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"

            def build(path, lines, x=40, width=300):
                document = canvas.Canvas(str(path), pagesize=(width, 300))
                document.setFont("Helvetica", 8)
                for row in range(lines):
                    document.drawString(x, 240 - row * 12, "Reference text tail")
                document.showPage()
                document.save()

            build(source, 2)
            for name, args in {"identical": (2,), "deleted": (1,), "moved": (2, 80),
                               "resized": (2, 40, 320), "blank": (0,)}.items():
                with self.subTest(name=name):
                    target = root / f"{name}.pdf"
                    build(target, *args)
                    report = inspect_pdf_pair(source_pdf=source, translated_pdf=target,
                                              output_dir=root / name, dpi=72)
                    page = report["pages"][0]
                    self.assertLess(page["translated_nonwhite_ratio"], 0.01)
                    self.assertEqual(bool(page.get("sparse_source_pixels_identical")),
                                     name == "identical")
                    self.assertEqual(any("疑似空白" in error for error in report["errors"]),
                                     name != "identical")

    def test_lost_image_and_vector_table_are_errors(self) -> None:
        """译文页丢失图片或矢量表格时必须阻止 QA，而不只是发出警告。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "figure.png"
            Image.new("RGB", (120, 80), "steelblue").save(image)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _build_pdf(source, pagesize=A4, label="Source", image=image)

            _width, height = A4
            document = canvas.Canvas(str(translated), pagesize=A4)
            document.setFont("Helvetica", 9)
            # 译文保留足够正文以通过空白页检查，但故意不绘制图片和矢量表格。
            for row in range(24):
                document.drawString(
                    40,
                    height - 50 - row * 22,
                    f"Translated paragraph {row + 1}: E = mc^2",
                )
            document.showPage()
            document.save()

            report = inspect_pdf_pair(
                source_pdf=source,
                translated_pdf=translated,
                output_dir=root / "qa",
                dpi=72,
            )
            self.assertTrue(any("图片对象减少" in error for error in report["errors"]))
            self.assertTrue(any("矢量绘图减少" in error for error in report["errors"]))
            page = report["pages"][0]
            self.assertGreater(page["source_vector_drawings"], 0)
            self.assertEqual(page["translated_vector_drawings"], 0)
            self.assertTrue(page["missing_vector_drawings"])
            self.assertTrue(all("bbox" in item and "area" in item for item in page["missing_vector_drawings"]))

    def test_standalone_qa_compares_source_without_review_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "annotated.pdf", root / "clean.pdf"
            with fitz.open() as document:
                page = document.new_page(width=300, height=300)
                page.insert_text((20, 30), "Paper")
                page.draw_rect((20, 34, 30, 40))
                page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(20, 20, 45, 32),
                                  "uri": "https://example.org/article"})
                document.save(target)
                page.add_highlight_annot((18, 18, 55, 34))
                page.add_text_annot((80, 65), "Review comment")
                document.save(source)
            source_bytes = source.read_bytes()
            report = inspect_pdf_pair(source_pdf=source, translated_pdf=target,
                                      output_dir=root / "qa", dpi=72)
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["pages"][0]["source_vector_drawings"], 1)
            self.assertTrue(report["pages"][0]["sparse_source_pixels_identical"])
            self.assertEqual(source.read_bytes(), source_bytes)

            leaked = inspect_pdf_pair(source_pdf=source, translated_pdf=source,
                                      output_dir=root / "leaked", dpi=72)
            self.assertIn("译文第1页仍含非链接批注", leaked["errors"])

    def test_missing_link_icons_report_bbox_area_and_red_boxes(self) -> None:
        """真实论文暴露的小型链接图标缺失必须可定位，而不只报告数量。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            translated = root / "translated.pdf"
            _build_link_icon_pdf(source, include_icons=True)
            _build_link_icon_pdf(translated, include_icons=False)

            report = inspect_pdf_pair(
                source_pdf=source,
                translated_pdf=translated,
                output_dir=root / "qa",
                dpi=72,
            )
            page = report["pages"][0]
            missing = page["missing_vector_drawings"]
            self.assertEqual(len(missing), 2)
            self.assertTrue(all(item["area"] > 0 for item in missing))

            comparison_path = Path(str(page["comparison"]))
            with Image.open(comparison_path).convert("RGB") as comparison:
                red_pixels = sum(
                    red > 200 and green < 80 and blue < 80
                    for red, green, blue in comparison.getdata()
                )
            self.assertGreater(red_pixels, 0)


if __name__ == "__main__":
    unittest.main()
