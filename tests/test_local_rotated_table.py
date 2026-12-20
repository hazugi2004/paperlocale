"""混合方向表格的译注与原表、页链接分别核验。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
from pypdf.generic import DictionaryObject, NameObject

from paperlocale.domains import load_domain_pack
from paperlocale.local_table_precision import _replacement
from paperlocale.preserved_workflow import run_preserved
from paperlocale.providers import Translation, TranslationProvider
from paperlocale.source_layout import extract_layout
from paperlocale.workflow import initialize_run


class OfflineTableProvider(TranslationProvider):
    def translate(self, segments, context):
        targets = {
            'Table 1.': '表1. 研究站点概况。',
            'a Snow': 'a 积雪记录沿用发布单位。',
            'Horizontal': '横排正文应保持横向。',
        }
        return [Translation(segment.id, next(target for prefix, target in targets.items()
                                            if segment.source.startswith(prefix))) for segment in segments]


def _source(path, angle, *, intrusion=False):
    # 使用同一份水平源文的正反转来覆盖两种原生方向。回转后加真正横排正文。
    with fitz.open() as document:
        page = document.new_page(width=530, height=460)
        table = fitz.Rect(135, 80, 460, 189)
        page.draw_rect(table, color=None, fill=(.85, .9, .96))
        for y in (80, 112, 189):
            page.draw_line((135, y), (460, y), width=.4)
        for y in (99, 126, 145, 165):
            for x, text in ((140, 'Site'), (230, 'Code'), (330, 'Elevation')):
                page.insert_text((x, y), text, fontsize=9)
        page.insert_text((135, 69), 'Table 1. Overview of observational sites.', fontsize=10)
        page.insert_text((135, 203), 'a Snow records retain the published units.', fontsize=9)
        if intrusion:
            page.draw_circle((170, 66), 1, color=(1, 0, 0))
        page.set_rotation(angle)
        page.remove_rotation()
        page.insert_text((36, 490), 'Horizontal body remains horizontal.', fontsize=9)
        page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(15, 22, 35, 37),
                          'uri': 'https://example.org/untouched'})
        document.save(path)
    to_original = (fitz.Matrix(0, -1, 1, 0, 0, 530) if angle == 270
                   else fitz.Matrix(0, 1, -1, 0, 460, 0))
    return [{'page': 1, 'kind': 'table', 'rect': list(table * to_original)}]


class LocalRotatedTableTests(unittest.TestCase):
    def test_restore_only_unique_native_table_scope(self):
        font = DictionaryObject({NameObject('/Subtype'): NameObject('/Type1')})
        fonts = {NameObject('/F1'): font}
        rules = b'0 0 m 40 0 l S 0 10 m 40 10 l S 0 20 m 40 20 l S\n'
        cells = b'BT /F1 8 Tf 8 10 Td [(North)-250(South)]TJ ET\n'
        caption = b'BT /F1 8 Tf 8 30 Td (Old caption text)Tj ET\n'
        original = b'q\n1 0 0 1 50.1 90.3 cm\n' + caption + b'q\n' + rules + cells + b'Q\nQ\n'
        tabular = b'q\n' + rules + cells.replace(b'-250', b'-250.00003') + b'Q\n'
        candidate = b'BT /F1 8 Tf (Already deleted elsewhere)Tj ET\n' + tabular
        restored = _replacement(original, candidate, fonts, fonts)
        self.assertIsNotNone(restored)
        self.assertIn(b'1 0 0 1 50.1 90.3 cm', restored)
        self.assertIn(cells, restored)
        self.assertNotIn(caption, restored)
        self.assertIsNone(_replacement(original, candidate + tabular, fonts, fonts))
        self.assertIsNone(_replacement(original.replace(cells, b'/Figure Do\n' + cells),
                                       candidate, fonts, fonts))
        self.assertIsNone(_replacement(original, candidate.replace(b'(South)', b'(East)'), fonts, fonts))

    def test_roundtrip_preserves_both_rotations_cells_and_links(self):
        for angle, direction in ((90, (0, 1)), (270, (0, -1))):
            with self.subTest(angle=angle), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source, run = root / 'source.pdf', root / 'run'
                detections = _source(source, angle)
                initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
                font = root / 'font.ttf'
                font.write_bytes(fitz.Font('china-s').buffer)
                with patch('paperlocale.layout_detection.detect_regions', return_value=detections):
                    result = run_preserved(run, provider=OfflineTableProvider(),
                                           domain=load_domain_pack('ecology'), plan_path=None,
                                           font_file=font, paragraph=True, generate_qa=False)
                plan = json.loads((run / 'layout_plan.json').read_text())
                self.assertEqual(sum('local_rotation' in block for block in plan['blocks']), 2)
                with fitz.open(source) as original, fitz.open(result['rendered_pdf']) as candidate:
                    a, b = original[0], candidate[0]
                    self.assertEqual((a.rect, a.cropbox, a.rotation), (b.rect, b.cropbox, b.rotation))
                    self.assertEqual(a.get_links()[0]['uri'], b.get_links()[0]['uri'])
                    self.assertEqual(a.get_links()[0]['from'], b.get_links()[0]['from'])
                    for scale in (2, 4):
                        settings = {'clip': fitz.Rect(detections[0]['rect']), 'matrix': fitz.Matrix(scale, scale)}
                        self.assertEqual(a.get_pixmap(**settings).samples, b.get_pixmap(**settings).samples)
                    lines = {''.join(s['text'] for s in line['spans']): tuple(line['dir'])
                             for block in b.get_text('dict')['blocks'] for line in block.get('lines', [])}
                    self.assertEqual(lines['表1.研究站点概况。'], direction)
                    self.assertEqual(lines['a积雪记录沿用发布单位。'], direction)
                    self.assertEqual(lines['横排正文应保持横向。'], (1, 0))
                    self.assertNotIn('Overview of observational sites', b.get_text())

    def test_unrelated_paint_keeps_adjacent_rotated_note_unclassified(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.pdf'
            detections = _source(source, 270, intrusion=True)
            plan = extract_layout(source, detections, paragraph=True)
            self.assertFalse(any('local_rotation' in block for block in plan['blocks']))
            self.assertEqual(next(block['kind'] for block in plan['blocks']
                                  if block['text'].startswith('a Snow')), 'review')
