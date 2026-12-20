"""窄致谢栏与横跨主栏起始高度的真实书目。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.references import _reference_geometry
from paperlocale.source_layout import extract_layout, load_plan, save_json


def _rail_pdf(path, *, left_reference=False, separated=False):
    rail = [
        'Our thanks to the field team.',
        'Climate observations came',
        'from the mountain stations.',
        'We used the archive to check',
        'both calibration periods and',
        'recovered archived samples.',
        'All collaborators confirmed',
        'the metadata before release.',
    ]
    if left_reference:
        rail[-2] = 'Brown, B. (2020). Experiments.'
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        page.insert_text((36, 307), 'Acknowledgments', fontname='hebo', fontsize=7)
        for index, line in enumerate(rail):
            baseline = 317 + 10 * index + (24 if separated and index >= 4 else 0)
            page.insert_text((36, baseline), line, fontsize=7)
        page.insert_text((173, 345), 'References', fontname='hebo', fontsize=11)
        for index, name in enumerate(('Anderson', 'Booker', 'Carlson')):
            page.insert_text((173, 362 + 12 * index), f'{name}, A. B. (2012). Field validation of native '
                             'observations across plot inventories for monthly moisture and vegetation recovery.',
                             fontsize=7)
        document.save(path)


class AcknowledgmentSidebarTests(unittest.TestCase):
    def test_sidebar_coverage_and_old_plan_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'sidebars.pdf'
            _rail_pdf(source)
            legacy = extract_layout(source, [], paragraph=True, acknowledgment_sidebars=False)
            current = extract_layout(source, [], paragraph=True)
            self.assertEqual(current['reference_sidebar_revision'], 1)
            for name, plan in (('legacy', legacy), ('current', current)):
                path = root / f'{name}.json'
                save_json(path, plan)
                loaded, _ = load_plan(source, path, [], paragraph=True)
                self.assertEqual(loaded, plan)
            for plan, kind in ((legacy, 'reference'), (current, 'body')):
                continuation = next(b for b in plan['blocks'] if 'recovered archived samples' in b['text'])
                self.assertEqual(continuation['kind'], kind)
                references = [b for b in plan['blocks'] if 'native observations across plot' in b['text']]
                self.assertTrue(references)
                self.assertTrue(all(b['kind'] == 'reference' for b in references))
            [protected] = [r for r in current['protected_regions'] if r['kind'] == 'reference']
            self.assertGreater(protected['rect'][0], 170)

    def test_left_bibliography_and_discontinuous_text_keep_prior_scope(self):
        for options in ({'left_reference': True}, {'separated': True}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / 'two-column.pdf'
                _rail_pdf(source, **options)
                expected = _reference_geometry(source, visual_exclusions=[])
                actual = _reference_geometry(source, visual_exclusions=[], acknowledgment_sidebars=True)
                self.assertEqual(actual, expected)
                self.assertIn('recovered archived samples', actual[1])
                if options.get('left_reference'):
                    self.assertIn('Brown, B. (2020). Experiments.', actual[1])
