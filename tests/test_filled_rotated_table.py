"""局部竖排表号和续表说明只修改证实的两条题注行。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf as fitz

from paperlocale.diagnostics import LocatedError
from paperlocale.domains import load_domain_pack
from paperlocale.preserved_workflow import run_preserved
from paperlocale.providers import Translation, TranslationProvider
from paperlocale.rotated_caption import rotated_table_bands, verify_filled_table_captions
from paperlocale.source_layout import extract_layout, load_plan, units_from_plan
from paperlocale.workflow import initialize_run


class OfflineTitles(TranslationProvider):
    def translate(self, segments, context):
        targets = {'Table 1': '表1', 'Overview of regional measurement stations': '区域观测站概况',
                   'Continued': '续表'}
        return [Translation(segment.id, targets[segment.source]) for segment in segments]


def _source(path, *, defect=None):
    detections = []
    panel = fitz.Rect(42, 42, 378, 234)
    transform = fitz.Matrix(0, 1, -1, 0, 320, 0)
    with fitz.open() as document:
        for i in range(3):
            page = document.new_page(width=420, height=320)
            shape = page.new_shape()
            corner = fitz.Point(panel.x0 + 1, panel.y1) if defect == 'trapezoid' else panel.bl
            shape.draw_polyline([panel.tl, panel.tr, panel.br, corner])
            shape.finish(width=0, color=None, fill=(.94, .96, .98),
                         fill_opacity=.7 if defect == 'transparent' else 1)
            shape.commit()
            page.draw_rect((42, 78, 378, 78.7), color=None, fill=(0, 0, 0))
            if defect != 'missing-rule':
                page.draw_rect((42, 111, 378, 111.5), color=None, fill=(0, 0, 0))
            for x, heading, value in ((47, 'Source', 'Surface'), (127, 'Period', 'Annual'),
                                      (205, 'Method', 'Observed'), (290, 'Units', 'Kelvin')):
                page.insert_text((x, 96), heading, fontsize=10)
                page.insert_text((x, 130), value, fontsize=10)
            page.insert_text((46, 57), 'Table 1', fontsize=10, fontname='hebo')
            if defect != 'missing-title':
                title = 'Table 2 Overview of measurement stations' if defect == 'second-number' else (
                    'Continued' if i else 'Overview of regional measurement stations')
                page.insert_text((46, 73), title, fontsize=10, fontname='heit')
            if defect == 'paint':
                page.draw_circle((55, 55), 2, color=(1, 0, 0))
            page.set_rotation(90)
            page.remove_rotation()
            if defect == 'link':
                page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(47, 47, 72, 59) * transform,
                                  'uri': 'https://example.org/title'})
            page.insert_text((22, 413), 'Publication footer', fontsize=7)
            detections.extend([
                {'page': i + 1, 'kind': 'table', 'rect': list(panel * transform)},
                {'page': i + 1, 'kind': 'header-footer', 'rect': [20, 401, 110, 419]},
            ])
        document.save(path)
    return detections


class FilledRotatedTableTests(unittest.TestCase):
    def test_two_independent_caption_rows_on_each_page_and_verbatim_table(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, run = root / 'source.pdf', root / 'run'
            detections = _source(source)
            old_plan = extract_layout(source, detections, paragraph=True, filled_rotated_table_captions=False)
            old_path = root / 'revision-one.json'
            old_path.write_text(json.dumps(old_plan))
            self.assertEqual(load_plan(source, old_path, detections, paragraph=True)[0], old_plan)
            self.assertFalse(any('local_rotation' in block for block in old_plan['blocks']))

            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            font = root / 'font.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            # 通过本地字体夹具进入粗体渲染分支，单测不依赖可选的 BabelDOC 或字体下载。
            assets = Mock()
            assets.get_font_and_metadata.return_value = (font, {})
            with (
                patch.dict('sys.modules', {'babeldoc.assets.assets': assets}),
                patch('paperlocale.layout_detection.detect_regions', return_value=detections),
            ):
                result = run_preserved(run, provider=OfflineTitles(), domain=load_domain_pack('ecology'),
                                       plan_path=None, font_file=font, paragraph=True, generate_qa=False)
            assets.get_font_and_metadata.assert_called_once_with('SourceHanSerifCN-Bold.ttf')
            plan = json.loads((run / 'layout_plan.json').read_text())
            units = [u for u in units_from_plan(plan, paragraph=True) if 'local_rotation' in u]
            self.assertEqual(len(units), 6)
            preflight = json.loads((run / 'preflight_report.json').read_text())
            self.assertEqual(preflight['filled_rotated_table_pages'], [1, 2, 3])
            with fitz.open(source) as original, fitz.open(result['rendered_pdf']) as candidate:
                self.assertEqual(verify_filled_table_captions(original, candidate, units), [1, 2, 3])
                for i, (a, b) in enumerate(zip(original, candidate)):
                    self.assertEqual((a.mediabox, a.cropbox, a.rotation), (b.mediabox, b.cropbox, b.rotation))
                    native = {''.join(s['text'] for s in ln['spans']): tuple(ln['dir'])
                              for block in b.get_text('dict')['blocks'] for ln in block.get('lines', [])}
                    self.assertEqual(native['表1'], (0, 1))
                    self.assertEqual(native['续表' if i else '区域观测站概况'], (0, 1))
                    self.assertEqual(native['Publication footer'], (1, 0))
                    self.assertNotIn('Table 1', native)
                band = units[0]['local_rotation']
                table = fitz.Rect(band['table_rect'])
                page = candidate[units[0]['frames'][0]['page'] - 1]
                page.draw_rect(table + (1, 1, -1, -1), color=None, fill=(1, 0, 0))
                with self.assertRaisesRegex(LocatedError, '表体或底色保护像素发生变化'):
                    verify_filled_table_captions(original, candidate, units)

    def test_nonrectangular_or_interfering_sources_do_not_unlock_table_title_rows(self):
        defects = ('trapezoid', 'transparent', 'missing-rule', 'missing-title',
                   'second-number', 'paint', 'link')
        with tempfile.TemporaryDirectory() as folder:
            for defect in defects:
                with self.subTest(defect=defect):
                    source = Path(folder) / (defect + '.pdf')
                    detections = _source(source, defect=defect)
                    with fitz.open(source) as document:
                        self.assertEqual(rotated_table_bands(document[0], detections[:2], filled=True), ({}, []))
