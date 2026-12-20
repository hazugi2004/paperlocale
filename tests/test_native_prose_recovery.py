"""原生版面正文恢复的合成 PDF 回归。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.safe_text import prepare_source_layer, safe_erase_rectangles
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


class NativeProseRecoveryTests(unittest.TestCase):
    def test_first_page_affiliation_is_local_and_backmatter_still_spans_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'affiliations.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 80), 'Observations of seasonal water supply', fontsize=20)
                page.insert_text((40, 160), 'General observations start in the left column.', fontsize=10)
                page.insert_text((40, 390), 'AFFILIATIONS: Field Research Institute', fontsize=8, fontname='hebo')
                page.insert_text((40, 403), 'Coastal Ecology Laboratory', fontsize=8)
                page.insert_text((40, 416), 'CORRESPONDING AUTHOR: field@example.org', fontsize=8, fontname='hebo')
                page.insert_text((330, 170), 'Evidence from the right column follows.', fontsize=10)
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 100), 'Field measurements continue on the next page.', fontsize=10)
                page.insert_text((40, 300), 'Author affiliations', fontsize=10, fontname='hebo')
                page.insert_text((40, 350), 'Instrument Support Center, Example City.', fontsize=10)
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 100), 'The contact directory continues on this page.', fontsize=10)
                page.insert_text((40, 200), 'Methods', fontsize=12, fontname='hebo')
                page.insert_text((40, 240), 'Field stations record the water balance.', fontsize=10)
                document.save(source)
            current = extract_layout(source, paragraph=True)
            frozen = extract_layout(source, paragraph=True, native_prose_recovery=False)
            by_prefix = lambda plan, prefix: next(b['kind'] for b in plan['blocks'] if b['text'].startswith(prefix))
            self.assertEqual(current['native_prose_recovery_revision'], 1)
            self.assertEqual(by_prefix(current, 'AFFILIATIONS:'), 'preserve')
            self.assertEqual(by_prefix(current, 'CORRESPONDING AUTHOR:'), 'preserve')
            self.assertEqual(by_prefix(current, 'Evidence from the right'), 'body')
            self.assertEqual(by_prefix(current, 'Field measurements continue'), 'body')
            self.assertEqual(by_prefix(current, 'The contact directory'), 'preserve')
            self.assertEqual(by_prefix(current, 'Field stations record'), 'body')
            self.assertEqual(by_prefix(frozen, 'Evidence from the right'), 'preserve')
            path = Path(directory) / 'legacy-layout.json'
            save_json(path, frozen)
            self.assertEqual(load_plan(source, path, paragraph=True)[0], frozen)

    def test_table_title_only_opens_the_witnessed_native_text_window(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'table.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.draw_rect((40, 100, 300, 122), fill=(.5, .7, .8))
                page.draw_rect((40, 122, 300, 145))
                page.draw_rect((40, 145, 300, 168))
                page.draw_line((150, 122), (150, 168))
                page.insert_text((54, 116), 'TABLE 2. Properties of the sampling schedule.', fontsize=9)
                page.insert_text((51, 138), 'Sampling period', fontsize=9)
                page.insert_text((170, 138), 'Units', fontsize=9)
                page.insert_text((51, 161), 'Afternoon', fontsize=9)
                page.insert_text((170, 161), 'Hours', fontsize=9)
                document.save(source)
            with fitz.open(source) as doc:
                title = next(b[:4] for b in doc[0].get_text('blocks') if b[4].startswith('TABLE'))
            detections = [
                {'page': 1, 'kind': 'table', 'rect': [40, 99, 300, 168]},
                {'page': 1, 'kind': 'table_caption', 'rect': list(title)},
            ]
            plan = extract_layout(source, detections, paragraph=True)
            caption = next(b for b in plan['blocks'] if b['text'].startswith('TABLE'))
            self.assertEqual(caption['kind'], 'caption')
            self.assertTrue(any(b['text'].startswith('Sampling period') and b['kind'] == 'table' for b in plan['blocks']))
            tables = [fitz.Rect(r['rect']) for r in plan['protected_regions'] if r['kind'] == 'table']
            self.assertFalse(any(r.intersects(fitz.Rect(caption['rect'])) for r in tables))
            self.assertTrue(all(any(fitz.Point(*p) in r for r in tables)
                                for p in [(41, 110), (80, 122), (55, 136), (175, 161)]))
            without_caption_evidence = extract_layout(source, detections[:1], paragraph=True)
            self.assertEqual(next(b['kind'] for b in without_caption_evidence['blocks']
                                  if b['text'].startswith('TABLE')), 'table')
            editable = caption['parts']
            protected = plan['protected_regions']
            before_redaction = safe_erase_rectangles(editable, protected, source)
            erased = prepare_source_layer(source, editable, protected, before_redaction)
            with fitz.open(stream=erased, filetype='pdf') as document:
                text = document[0].get_text()
                self.assertNotIn('TABLE', text)
                self.assertIn('Sampling period', text)

    def test_split_table_title_requires_native_separator_and_caption_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'split-title.pdf'
            with fitz.open() as document:
                for number in range(1, 4):
                    page = document.new_page(width=600, height=800)
                    if number != 2:
                        page.draw_rect((40, 118.5, 400, 119), color=None, fill=(0, 0, 0))
                    page.insert_text((52, 103), f'Table {number}', fontsize=8, fontname='tibo')
                    page.insert_text((52, 114), 'Properties of the sampling schedule', fontsize=8, fontname='tiit')
                    page.insert_text((52, 130), 'Time of day', fontsize=8, fontname='tiro')
                    page.insert_text((52, 149), 'Afternoon', fontsize=8, fontname='tiro')
                document.save(source)
            detections = [{'page': n, 'kind': 'table', 'rect': [40, 105.9, 400, 160]} for n in range(1, 4)]
            detections += [{'page': n, 'kind': 'table_caption', 'rect': [50, 93, 173, 117]} for n in (1, 2)]
            plan = extract_layout(source, detections, paragraph=True)
            self.assertEqual(plan['split_table_title_revision'], 1)
            for n in range(1, 4):
                title, = [b for b in plan['blocks'] if b['page'] == n and 'Properties of' in b['text']]
                self.assertEqual(title['kind'], 'caption' if n == 1 else 'table')
                if n == 1:
                    self.assertEqual(len(title['parts']), 2)
                    areas = [fitz.Rect(r['rect']) for r in plan['protected_regions']
                             if r['page'] == n and r['kind'] == 'table']
                    self.assertTrue(all(any(fitz.Point(*p) in r for r in areas)
                                        for p in [(65, 118.75), (60, 125), (63, 147), (380, 110)]))
            old = extract_layout(source, detections, paragraph=True, split_table_titles=False)
            old_title, = [b for b in old['blocks'] if b['page'] == 1 and 'Properties of' in b['text']]
            self.assertEqual(old_title['kind'], 'table')
            legacy = Path(directory) / 'legacy-layout.json'
            save_json(legacy, old)
            self.assertEqual(load_plan(source, legacy, detections, paragraph=True)[0], old)

    def test_drop_cap_uses_a_separate_ink_region_and_normal_paragraph_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'drop-cap.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                # 内嵌字体让测试走真实字形绑定和删除预检。
                page.insert_font(fontname='fixture', fontbuffer=fitz.Font('tiro').buffer)
                page.insert_text((68, 136), 'R', fontsize=45, fontname='fixture')
                for x, y, text in [
                    (102, 111, 'ainfall and runoff explain spatial differences.'),
                    (102, 123.5, 'Soils also retain substantial amounts of precipita-'),
                    (102, 136, 'tion during the early growing season.'),
                    (72, 148.5, 'Field measurements confirm the regional pattern.'),
                    (72, 161, 'These readings remain valid through the spring.'),
                ]:
                    page.insert_text((x, y), text, fontsize=10, fontname='fixture')
                page.insert_text((310, 175), 'X', fontsize=24, fontname='fixture')
                document.save(source)
            detections = [{'page': 1, 'kind': 'plain text', 'rect': [65, 100, 330, 171]}]
            plan = extract_layout(source, detections, paragraph=True)
            units = units_from_plan(plan, paragraph=True)
            unit = next(u for u in units if u.get('source_edits'))
            self.assertTrue(unit['source'].startswith('Rainfall and runoff'))
            self.assertIn('precipitation during', unit['source'])
            self.assertEqual({f['size'] for f in unit['frames']}, {10})
            self.assertEqual([b['text'] for b in plan['blocks'] if b['kind'] == 'formula'], ['X'])
            edit, = unit['source_edits']
            self.assertEqual(edit['text'], 'R')
            self.assertLess(edit['rect'][3], edit['chars'][0]['rect'][3])
            protected = [b for b in plan['blocks'] if b['kind'] == 'formula']
            erased = prepare_source_layer(source, [edit], protected,
                                          safe_erase_rectangles([edit], protected, source))
            with fitz.open(stream=erased, filetype='pdf') as document:
                text = document[0].get_text()
                self.assertNotIn('\nR\n', '\n' + text)
                self.assertIn('Field measurements', text)
                self.assertIn('X', text)
