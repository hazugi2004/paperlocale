import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import pymupdf as fitz

from paperlocale.inline_vectors import remove_strokes, select_strokes, verify_strokes, write_strokes
from paperlocale.source_layout import extract_layout, units_from_plan


def fixture(path, *, rule=True, denominator=True):
    """实际 PDF 以两个小字号文本行和独立填充矩形绘制分式，紧邻普通正文。"""
    with fitz.open() as document:
        page = document.new_page(width=300, height=250)
        font = fitz.Font('tiro')
        page.insert_font(fontname='Fixture', fontbuffer=font.buffer)
        commands = []

        def text(value, x, y, *, size=10):
            encoded = ''.join(f'{font.has_glyph(ord(c)):04x}' for c in value)
            commands.append(f'BT /Fixture {size} Tf 1 0 0 1 {x} {250-y} Tm <{encoded}> Tj ET')

        for index, prefix in enumerate(('We used both', 'and')):
            baseline = 80 + index*14
            text(prefix, 35, baseline)
            x = 35 + font.text_length(prefix, fontsize=10) + 2
            width = font.text_length('δTa', fontsize=7)
            if rule:
                commands.append(f'q 0 g {x} {250-baseline+1.8} {width} 0.35 re f Q')
            text('δTa', x, baseline-3, size=7)
            if denominator:
                text('δTr', x+.2, baseline+3, size=7)
            # 开头的字面空格与分数线横向重叠，实际首个正文字形在横线右侧。
            text(' estimates from observations.', x+width-1.2, baseline)
        stream = document.get_new_xref()
        document.update_object(stream,'<<>>')
        document.update_stream(stream,'\n'.join(commands).encode())
        page.set_contents(stream)
        document.save(path)


class FilledFractionTests(unittest.TestCase):
    def test_derivatives_move_as_one_fraction_and_keep_prose_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'fraction.pdf'
            fixture(path)
            units = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)
            fractions = [a for u in units for a in u['anchors'] if a.get('strokes')]
            self.assertEqual([a['text'] for a in fractions], ['δTa/δTr']*2)
            prose = ' '.join(u['source'] for u in units)
            self.assertRegex(prose, r'both\s*\{v\d+\}\s*estimates')
            self.assertRegex(prose, r'and\s*\{v\d+\}\s*estimates')
            cleaned, proof = remove_strokes(path.read_bytes(), fractions)
            self.assertEqual(len(proof), 2)
            with fitz.open(stream=cleaned, filetype='pdf') as doc:
                self.assertEqual(doc[0].get_drawings(), [])
                strokes = [a['strokes'][0] for a in fractions]
                shift = (19.13, -24.57)
                write_strokes(doc[0], strokes, shift)
                with fitz.open(stream=doc.tobytes(), filetype='pdf') as persisted:
                    self.assertEqual(len(verify_strokes(persisted[0], strokes, shift)), 2)
            old = units_from_plan(extract_layout(path, paragraph=True, native_inline_math=4), paragraph=True)
            self.assertFalse(any(a.get('strokes') for u in old for a in u['anchors']))

    def test_native_fills_are_removed_before_text_rewrites_rectangles(self):
        from paperlocale.domains import load_domain_pack
        from paperlocale.preserved_workflow import run_preserved
        from paperlocale.workflow import initialize_run

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, run = root/'source.pdf', root/'run'
            fixture(source)
            font = root/'font.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            with patch('paperlocale.layout_detection.detect_regions', return_value=[]):
                report = run_preserved(run, provider=None, domain=load_domain_pack('ecology'),
                                       plan_path=None, font_file=font, paragraph=True, preflight_only=True)
            self.assertEqual(report['status'], 'preflight_passed')
            self.assertEqual(len(report['inline_strokes']), 2)
            for entry in report['inline_strokes']:
                self.assertEqual(entry['removed_native'], entry['source_native'])
                self.assertTrue(entry['other_drawings_unchanged'])

    def test_missing_rule_or_denominator_keeps_other_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'incomplete.pdf'
            for options in ({'rule': False}, {'denominator': False}):
                fixture(path, **options)
                units = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)
                self.assertFalse(any(a.get('strokes') for u in units for a in u['anchors']))

    def test_clipped_fill_cannot_be_moved(self):
        with fitz.open() as doc:
            page = doc.new_page()
            ref = doc.get_new_xref()
            doc.update_object(ref, '<<>>')
            doc.update_stream(ref, b'q 0 0 200 200 re W n 32 150 12 .3 re f Q')
            page.set_contents(ref)
            with self.assertRaisesRegex(ValueError, 'unsupported'):
                select_strokes(page, page.get_drawings())
