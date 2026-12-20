"""跨行行内标题与普通全大写词的合成回归。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf as fitz

from paperlocale.contracts import protected_counts, validate_translation
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


def write_fixture(path):
    with fitz.open() as doc:
        page = doc.new_page()
        for start, end, y, x in [
            ('SENSOR DESIGN SPECIFI-', 'CATIONS.', 100, 60),
            ('SENSOR DESIGN SPECIFI-', 'CATIONS.', 220, 90),
            ('SENSOR DESIGN MULTI-', 'CHANNEL.', 340, 60),
        ]:
            page.insert_text((60, y), start, fontsize=10, fontname='hebo')
            page.insert_text((x, y + 12), end, fontsize=10, fontname='hebo')
            following = x + fitz.get_text_length(end, fontname='hebo', fontsize=10)
            page.insert_text((following, y + 12), ' These instruments collect samples.', fontsize=10)
            page.insert_text((60, y + 24), 'Every sample has a calibration record.', fontsize=10)
        doc.save(path)


class WrappedRunInHeadingTests(unittest.TestCase):
    def test_heading_uses_the_complete_word_and_keeps_the_original_glyphs(self):
        with TemporaryDirectory() as scratch:
            source = Path(scratch) / 'heading.pdf'
            write_fixture(source)
            plan = extract_layout(source, paragraph=True)
            title, = [block for block in plan['blocks'] if block.get('wrapped_run_in_heading')]
            self.assertEqual(title['text'], 'SENSOR DESIGN SPECIFICATIONS.')
            self.assertEqual([p['text'] for p in title['parts']], ['SENSOR DESIGN SPECIFI-', 'CATIONS.'])
            self.assertEqual(title['parts'][0]['chars'][-1]['text'], '-')
            units = units_from_plan(plan, paragraph=True)
            headline, = [unit for unit in units if title['id'] in unit['blocks']]
            self.assertEqual(headline['source'], title['text'])
            self.assertEqual(headline['blocks'], [title['id']])
            self.assertTrue(any(unit['source'].startswith('These instruments collect samples.') for unit in units))

            legacy = extract_layout(source, paragraph=True, wrapped_run_in_headings=False)
            self.assertNotIn('wrapped_run_in_heading_revision', legacy)
            self.assertTrue(any(unit['source'] == 'SENSOR DESIGN SPECIFI-'
                                for unit in units_from_plan(legacy, paragraph=True)))
            for name, expected in [('new', plan), ('old', legacy)]:
                path = Path(scratch) / f'{name}.json'
                save_json(path, expected)
                self.assertEqual(load_plan(source, path, paragraph=True)[0], expected)

    def test_shared_contract_keeps_scientific_identifiers_and_values(self):
        source = 'THE OPERATIONAL SIMULATION RESULTS: NDVI 2 mm.'
        self.assertEqual(protected_counts(source)['abbreviation'], {'NDVI': 1})
        clean = '业务模拟结果：NDVI 2 mm。'
        self.assertEqual(validate_translation(source, clean), [])
        self.assertTrue(any('abbreviation' in error
                            for error in validate_translation(source, clean.replace('NDVI', '植被指数'))))
        self.assertTrue(any('quantity' in error
                            for error in validate_translation(source, clean.replace('2 mm', '3 mm'))))
        for title, target in [
            ('DATA SPECIFICATIONS.', '数据规范。'),
            ('BACKGROUND. VALIDATION AND SCIENCE.', '背景。验证与科学研究。'),
            ('DATA DISTRIBUTION.', '数据分发。'),
            ('VEGETATION, SOILS, AND ELEVATION.', '植被、土壤与高程。'),
            ('DOWNWARD {v0} RADIATION.', '向下{v0}辐射。'),
        ]:
            with self.subTest(title=title):
                self.assertEqual(validate_translation(title, target), [])
        self.assertEqual(protected_counts('PLACE TERM RESULTS.')['abbreviation'], {'PLACE': 1, 'TERM': 1})
        self.assertTrue(validate_translation('PLACE TERM RESULTS.', '试验结果。'))
        self.assertEqual(protected_counts('FIG settings and FIG. 2.')['abbreviation'], {'FIG': 1})
        self.assertEqual(validate_translation('FIG. 2. Observation data.', '图 2。观测资料。'), [])
        self.assertTrue(validate_translation('FIG. 2. Observation data.', '图 3。观测资料。'))
