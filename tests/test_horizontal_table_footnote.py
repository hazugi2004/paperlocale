"""表体具有原生末线时，外置脚注可在原框内翻译。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.font_geometry import line_ink
from paperlocale.paragraph_layout import fit_paragraph
from paperlocale.safe_text import prepare_source_layer, safe_erase_rectangles
from paperlocale.source_layout import extract_layout, load_plan, save_json
from paperlocale.table_footnote import trim_table_footnotes


_TABLE = {'page': 1, 'kind': 'table', 'rect': [47, 96, 303, 158.5]}
_NOTE = {'page': 1, 'kind': 'table_footnote', 'rect': [47, 153, 126, 164]}


def _source(path, *, variation=None):
    with fitz.open() as document:
        page = document.new_page(width=400, height=510)
        page.draw_line((50, 100), (300, 100), width=.4)
        page.insert_text((52, 122), 'Group A', fontsize=8)
        page.insert_text((245, 122), '36.7', fontsize=8)
        if variation != 'no closing rule':
            page.draw_line((50, 150), (300, 150), width=.4)
        note = 'Dataset only.' if variation == 'no marker' else '* Dataset only.'
        page.insert_text((50, 160), note, fontsize=7)
        if variation == 'other text':
            page.insert_text((205, 158), 'Separate field', fontsize=6)
        if variation == 'other vector paint':
            page.draw_rect((185, 154, 193, 157), fill=(.2, .2, .7))
        document.save(path)


class HorizontalTableFootnoteTests(unittest.TestCase):
    def test_recovers_only_visual_padding_after_the_rule_and_reloads_old_plans(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'table.pdf'
            _source(source)
            old = extract_layout(source, [_TABLE, _NOTE], paragraph=True, horizontal_table_footnotes=False)
            revised = extract_layout(source, [_TABLE, _NOTE], paragraph=True)
            self.assertNotIn('horizontal_table_footnote_revision', old)
            previous = extract_layout(source, [_TABLE, _NOTE], paragraph=True, horizontal_table_footnotes=1)
            self.assertEqual(previous['horizontal_table_footnote_revision'], 1)
            self.assertEqual(revised['horizontal_table_footnote_revision'], 2)
            self.assertIn(_TABLE, old['protected_regions'])
            self.assertNotIn(_TABLE, revised['protected_regions'])
            region, = [r for r in revised['protected_regions'] if r['kind'] == 'table']
            self.assertEqual(region['rect'][:3], _TABLE['rect'][:3])
            self.assertAlmostEqual(region['rect'][3], 150.7, places=3)
            for label, plan in [('old', old), ('previous', previous), ('new', revised)]:
                plan_path = Path(directory) / f'{label}.json'
                save_json(plan_path, plan)
                self.assertEqual(load_plan(source, plan_path, [_TABLE, _NOTE], paragraph=True)[0], plan)
            note, = [b for b in revised['blocks'] if 'Dataset only.' in b['text']]
            self.assertEqual(note['kind'], 'body')
            self.assertTrue(note['horizontal_table_footnote'])
            self.assertFalse(any(b.get('horizontal_table_footnote') for b in previous['blocks']))
            self.assertTrue(all(b['kind'] == 'table' for b in revised['blocks'] if b is not note))
            editable = note['parts']
            protected = revised['protected_regions'] + [b for b in revised['blocks'] if b is not note]
            erase = safe_erase_rectangles(editable, protected, source)
            prepared = prepare_source_layer(source, editable, protected, erase)
            with fitz.open(source) as before, fitz.open(stream=prepared) as after:
                self.assertNotIn('Dataset only.', after[0].get_text())
                for scale in (2, 4):
                    args = {'clip': fitz.Rect(region['rect']), 'matrix': fitz.Matrix(scale, scale)}
                    self.assertEqual(before[0].get_pixmap(**args).samples, after[0].get_pixmap(**args).samples)

    def test_keeps_the_table_box_for_ambiguous_or_incomplete_evidence(self):
        for variation in ('no closing rule', 'no marker', 'other text', 'other vector paint',
                          'no detection', 'ambiguous table'):
            with self.subTest(variation=variation), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'table.pdf'
                _source(source, variation=variation)
                regions = [_TABLE] if variation == 'no detection' else [_TABLE, _NOTE]
                if variation == 'ambiguous table':
                    regions.append({**_TABLE, 'rect': [48, 95, 304, 159]})
                with fitz.open(source) as document:
                    page = document[0]
                    self.assertFalse(trim_table_footnotes(page, page.get_text('rawdict')['blocks'], regions))

    def test_single_line_footnote_period_uses_ink_and_stays_inside(self):
        font = fitz.Font('china-s')
        size = 10
        token = 'ID2015'
        left, _, _, _ = line_ink(font, token, size)
        origin = max(0, -left) + font.text_length(token, fontsize=size)
        period_left, _, period_right, _ = line_ink(font, '。', size)
        right = origin + period_right + .1
        note_frame = {'page': 1, 'rect': [0, 0, right, 12], 'size': size,
                      'bold': False, 'leading': 12, 'weight': 1, 'indent': 0,
                      'horizontal_table_footnote': True}
        unit = {'id': 'table-footnote', 'source': 'ID2015.', 'anchors': [], 'frames': [note_frame]}
        placed = fit_paragraph(unit, token+'。', font, size, None)
        self.assertEqual(''.join(item['target'] for item in placed), token+'。')
        self.assertTrue(all(fitz.Rect(note_frame['rect']).contains(fitz.Rect(item['rect'])) for item in placed))
        self.assertGreater(origin + font.text_length('。', fontsize=size), right)
        for frame, target in (({**note_frame, 'horizontal_table_footnote': False}, token+'。'),
                              ({**note_frame, 'rect': [0, 0, right-.2, 12]}, token+'。'),
                              ({**note_frame, 'obstacles': [[origin+period_left, 0, right, 12]]}, token+'。'),
                              (note_frame, token+'。后文'), (note_frame, token+'，')):
            with self.subTest(frame=frame, target=target), self.assertRaisesRegex(ValueError, '完整译文无法放入'):
                fit_paragraph({**unit, 'frames': [frame]}, target, font, size, None)
