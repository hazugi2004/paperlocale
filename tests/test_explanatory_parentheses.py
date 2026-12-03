"""解释性括号和行内化学式分别归属正文和原生字形。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.paragraph_layout import bind_inline_glyphs
from paperlocale.source_layout import anchor_errors, extract_layout, load_plan, save_json, units_from_plan


def specimen(path, prefix, suffix, *, subscript=True):
    with fitz.open() as doc:
        page = doc.new_page()
        text = prefix + 'CO'
        page.insert_text((40, 80), text, fontname='tiro', fontsize=10)
        x = 40 + fitz.get_text_length(text, fontname='tiro', fontsize=10)
        size, y = (7.5, 81.6) if subscript else (10, 80)
        page.insert_text((x, y), '2', fontname='tiro', fontsize=size)
        x += fitz.get_text_length('2', fontname='tiro', fontsize=size)
        page.insert_text((x + .35, 80), suffix, fontname='tiro', fontsize=10)
        doc.save(path)


class ExplanatoryParenthesisTests(unittest.TestCase):
    def test_source_and_translation_own_both_sides_of_the_explanation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'source.pdf'
            specimen(path, 'Forests became neutral (i.e. turning into a source of ', ') from July.')
            old = extract_layout(path, paragraph=True, inline_fragments=2)
            saved = Path(folder) / 'saved.json'
            save_json(saved, old)
            self.assertEqual(load_plan(path, saved, paragraph=True)[0], old)
            old_unit = units_from_plan(old, paragraph=True)[0]
            unit = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)[0]
            self.assertEqual([a['text'] for a in old_unit['anchors']], ['CO2)'])
            self.assertEqual([a['text'] for a in unit['anchors']], ['CO2'])
            self.assertIn('of {v0}) from July', unit['source'])
            self.assertEqual(unit['anchors'][0]['chars'], old_unit['anchors'][0]['chars'][:3])
            bind_inline_glyphs(path, [unit])
            self.assertEqual([g['text'] for g in unit['anchors'][0]['glyphs']], list('CO2'))
            self.assertEqual(anchor_errors(unit, '森林碳收支转为中性（即成为{v0}的排放源）。'), [])
            self.assertTrue(anchor_errors(unit, '森林碳收支转为中性（即成为{v0}的排放源。'))

    def test_math_parentheses_nested_or_unmatched_closers_keep_the_old_plan_parts(self):
        for prefix, suffix, subscript in [
                ('Compare f(', ') in spring.', True), ('Measure the gas (', ') in spring.', True),
                ('Compare (i.e. the value of f(', ')) in spring.', True),
                ('A continuation with ', ') in spring.', True),
                ('Compare (i.e. a source of ', ') in spring.', False)]:
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'source.pdf'
                specimen(path, prefix, suffix, subscript=subscript)
                old = extract_layout(path, paragraph=True, inline_fragments=2)
                new = extract_layout(path, paragraph=True)
                self.assertEqual(new['blocks'], old['blocks'])
