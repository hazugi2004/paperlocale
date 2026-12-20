"""字号较小的原生分式和大字号正文可被误拼成同一个 PDF 文本块。"""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.font_geometry import source_anchor_ink_rectangles
from paperlocale.paragraph_layout import attach_paragraph_obstacles, fit_paragraph
from paperlocale.safe_text import fixed_characters, prepare_source_layer, safe_erase_rectangles
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


def fraction_pdf(path, *, bar=True, numerator='err2', continuation='; the bias is negligible.'):
    with fitz.open() as doc:
        page = doc.new_page(width=600, height=800)
        fonts = {'FixtureRoman': fitz.Font('tiro'), 'FixtureItalic': fitz.Font('tiit'),
                 'FixtureSymbol': fitz.Font('symbol')}
        for name, font in fonts.items():
            page.insert_font(fontname=name, fontbuffer=font.buffer)

        def put(x, y, value, size=10, font='FixtureRoman'):
            page.insert_text((x, y), value, fontsize=size, fontname=font)
            return x+fonts[font].text_length(value, fontsize=size)

        for y in (150, 162):
            put(307, y, 'These readings are taken at two different times.')
        x = put(307, 200, 'The weights are ')
        for index, top in ((1, numerator), (2, 'err1')):
            if index == 2:
                x = put(x, 200, ', ')
            x = put(x, 200, 'k', font='FixtureItalic')
            x = put(x, 200, f'{index}')
            x = put(x+2, 200, '=', font='FixtureSymbol')+3
            bottom = 'err1+err2'
            width = fonts['FixtureRoman'].text_length(bottom, fontsize=7.6)
            top_width = fonts['FixtureRoman'].text_length(top, fontsize=7.6)
            put(x+(width-top_width)/2, 196, top, size=7.6)
            if bar:
                page.draw_line((x, 197.6), (x+width, 197.6), width=.46)
            put(x, 203.7, bottom, size=7.6)
            x += width+2
        put(x, 200, continuation)
        put(307, 212, 'we add the corrected values.')
        doc.save(path)


def glyphs(blocks):
    return Counter((c['text'], tuple(c['origin']), tuple(c['rect']))
                   for b in blocks for p in b['parts'] for c in p['chars'] if c['text'].strip())


class IndexedFractionsTests(unittest.TestCase):
    def test_adjacent_indexed_fractions_preserve_native_glyphs_and_bars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root/'adjacent.pdf'
            fraction_pdf(path)
            old = extract_layout(path, paragraph=True, native_inline_math=6)
            new = extract_layout(path, paragraph=True)
            fractions = [b for b in new['blocks'] if b.get('native_indexed_fraction')]
            self.assertEqual(new['native_inline_math_revision'], 7)
            self.assertFalse(any(b.get('native_indexed_fraction') for b in old['blocks']))
            self.assertEqual(len(fractions), 2)
            self.assertEqual(glyphs(new['blocks']), glyphs(old['blocks']))
            for index, fraction in enumerate(fractions, 1):
                self.assertTrue(all(part['fixed'] for part in fraction['parts']))
                value = ''.join(part['text'] for part in fraction['parts']).replace(' ', '')
                self.assertIn(f'k{index}=', value)
                self.assertIn('err1+err2', value)
            units = units_from_plan(new, paragraph=True)
            prose = ' '.join(unit['source'] for unit in units)
            self.assertIn('The weights are', prose)
            self.assertIn('the bias is negligible', prose)
            self.assertIn('we add the corrected values', prose)
            self.assertNotIn('err1', prose)
            editable = [piece for unit in units for slot in unit['slots'] for piece in slot]
            editable.extend(piece for unit in units for piece in unit['anchors'])
            protected = [b for b in new['blocks'] if b['kind'] not in {'body', 'caption'}]
            erased = safe_erase_rectangles(editable, protected, path)
            cleared_data = prepare_source_layer(path, editable, protected, erased)
            with fitz.open(path) as original, fitz.open(stream=cleared_data, filetype='pdf') as cleared:
                for drawing in original[0].get_drawings():
                    clip = drawing['rect']+(-.3, -.3, .3, .3)
                    matrix = fitz.Matrix(4, 4)
                    self.assertEqual(original[0].get_pixmap(matrix=matrix, clip=clip).samples,
                                     cleared[0].get_pixmap(matrix=matrix, clip=clip).samples)
            for name, plan in (('old', old), ('new', new)):
                plan_path = root/(name+'.json')
                save_json(plan_path, plan)
                replayed, _ = load_plan(path, plan_path, paragraph=True)
                self.assertEqual(replayed, plan)

    def test_missing_rule_or_unrelated_numerator_does_not_match(self):
        for options, expected in (({'bar': False}, 0), ({'numerator': 'abc2'}, 1),
                                  ({'continuation': ', and then'}, 1)):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'other.pdf'
                fraction_pdf(path, **options)
                plan = extract_layout(path, paragraph=True)
                self.assertEqual(sum(bool(b.get('native_indexed_fraction')) for b in plan['blocks']), expected)

    def test_shrinking_next_to_fixed_fractions_can_reuse_native_baselines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'continuation.pdf'
            fraction_pdf(path)
            plan = extract_layout(path, paragraph=True)
            units = units_from_plan(plan, paragraph=True)
            unit = next(u for u in units if 'the bias is negligible' in u['source'])
            self.assertEqual(unit['frames'][0]['indexed_fraction_baselines'], [200, 212])
            with fitz.open(path) as doc:
                obstacles, cache = [], {}
                for block in plan['blocks']:
                    if block.get('native_indexed_fraction'):
                        boxes = source_anchor_ink_rectangles(doc[0], fixed_characters(block), cache)
                        obstacles.extend(list(fitz.Rect(box)+(-.5, -.5, .5, .5)) for box in boxes)
                attach_paragraph_obstacles(units, {1: obstacles}, {1: doc[0].rect})
            baseline = deepcopy(unit)
            del baseline['frames'][0]['indexed_fraction_baselines']
            font = fitz.Font('china-s')
            target = '温度'*18
            with self.assertRaisesRegex(ValueError, '完整译文无法放入段落框'):
                fit_paragraph(baseline, target, font, None, None)
            fitted = fit_paragraph(unit, target, font, None, None)
            self.assertEqual(''.join(p['target'] for p in fitted), target)
            self.assertEqual([p['baseline'] for p in fitted], [200, 212])
            self.assertTrue(all(8 <= p['font_size'] <= 10 for p in fitted))
            self.assertTrue(all(not fitz.Rect(p['rect']).intersects(fitz.Rect(box))
                                for p in fitted for box in obstacles))


if __name__ == '__main__':
    unittest.main()
