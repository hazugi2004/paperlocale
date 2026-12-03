"""单层时段下标的源字形、限定范围和旧计划回放。"""
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.source_layout import _parts, extract_layout, load_plan, save_json


class DurationSubscriptTests(unittest.TestCase):
    def make_source(self, directory):
        path = Path(directory) / 'subscript.pdf'
        with fitz.open() as doc:
            page = doc.new_page()
            for i, (base, digits, suffix, rest, lower, small, gap) in enumerate([
                ('P', '90', ' d', ') and levels.', 1.5, 7.5, 0),
                ('f', '90', ' d', '(C) and levels.', 1.5, 7.5, 0),
                ('P', '90', ' days', ' remain.', 1.5, 7.5, 0),
                ('P', '90', ' d', ' remain.', 0, 10, 0),
                ('P', '90', ' d', ' remain.', 1.5, 7.5, 5),
            ]):
                y = 55 + 52*i
                # 物理接续由向前累加字体实际字宽得到；低位时段使用同一正体，
                # 包含源空格。对照分别改变后继普通词、字号/基线和排印间隙。
                x = 35
                for j, (text, face, sz, baseline) in enumerate([
                    ('The variable (' if i == 0 else 'The variable ', 'tiro', 10, y),
                    (base, 'tiit', 10, y), (digits, 'tiro', small, y + lower),
                    (suffix, 'tiro', small, y + lower), (rest, 'tiro', 10, y),
                ]):
                    if j == 3:
                        x += gap
                    page.insert_text((x, baseline), text, fontname=face, fontsize=sz)
                    x += fitz.get_text_length(text, fontname=face, fontsize=sz)
            page.insert_text((35,330), 'We count 90 d in summer.', fontname='tiro', fontsize=10)
            doc.save(path)
        return path

    def test_full_parenthesized_variable_uses_the_original_low_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = self.make_source(tmp)
            old = extract_layout(source, paragraph=True, script_geometry=9)
            checkpoint = Path(tmp) / 'old.json'
            save_json(checkpoint, old)
            self.assertEqual(load_plan(source, checkpoint, paragraph=True)[0], old)
            current = extract_layout(source, paragraph=True)
            def fixed(plan):
                return [part for b in plan['blocks'] for part in b['parts'] if part['fixed']]
            anchors = [p for p in fixed(current) if '90 d' in p['text']]
            self.assertEqual(len(anchors), 2, [p['text'] for p in anchors])
            self.assertEqual(anchors[0]['text'].strip(), '(P90 d)')
            equal_to_numbers = [c['origin'][1] for c in anchors[0]['chars'] if c['text'] in '90d']
            self.assertEqual(equal_to_numbers, [56.5]*3)
            self.assertFalse(any('90 d' in p['text'] for p in fixed(old)))
            prose = [p['text'] for b in current['blocks'] for p in b['parts'] if not p['fixed']]
            self.assertTrue(any('90 d in summer' in t for t in prose))
            self.assertTrue(any('days' in t for t in prose))

    def test_display_formula_has_no_inline_prose(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = self.make_source(tmp)
            with fitz.open(source) as doc:
                line = doc[0].get_text('rawdict')['blocks'][0]['lines'][0]
            block = {'_role': 'formula', 'lines': [line]}
            args = dict(paragraph=True, inline_fragments=3)
            self.assertEqual(_parts(block,1,[],script_geometry=10,**args),
                             _parts(block,1,[],script_geometry=9,**args))

    def test_math_argument_joins_the_duration_but_ordinary_prose_does_not(self):
        # 摘自第5页的字体切换：f 与 (A) 属数学字体，90 d 属独立低位正体 span。
        x = 20
        spans = []
        for value, font, size, baseline in [('Over 90 d, ', 'Times', 10, 100),
                ('f', 'MTMI', 10, 100), ('90 d', 'Times', 7.57, 101.5),
                ('(A)', 'MTMI', 10, 100), (' and a value.', 'Times', 10, 100)]:
            chars = []
            for letter in value:
                width = .17*size if letter == ' ' else .48*size
                chars.append({'c': letter, 'origin': (x, baseline),
                              'bbox': (x, baseline-size, x+width, baseline+1)})
                x += width
            spans.append({'chars': chars, 'font': font, 'size': size, 'flags': 0})
        block = {'_role': 'caption', 'lines': [{'dir': (1,0), 'spans': spans}]}
        pieces = _parts(block, 1, [], paragraph=True, script_geometry=10, inline_fragments=3)
        self.assertEqual([p['text'].strip() for p in pieces if p['fixed']], ['f90 d(A)'])
        self.assertTrue(any('Over 90 d,' in p['text'] for p in pieces if not p['fixed']))
        self.assertTrue(any('and a value' in p['text'] for p in pieces if not p['fixed']))
