"""已知 Copernicus 首页的单位编号须与同页的原生作者上标对应。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


class CopernicusFrontmatterTests(unittest.TestCase):
    def test_numbered_affiliation_requires_author_and_address_geometry(self):
        for case in ('complete', 'ordinary-number', 'wrong-author', 'after-abstract'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'article.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=520, height=640)

                    def center(baseline, spans):
                        lengths = [fitz.get_text_length(text, fontname=font, fontsize=size)
                                   for text, font, size, _ in spans]
                        x = (page.rect.width - sum(lengths)) / 2
                        for (text, font, size, lift), advance in zip(spans, lengths):
                            page.insert_text((x, baseline-lift), text, fontname=font, fontsize=size)
                            x += advance

                    page.insert_text((45, 45), 'Earth Syst. Sci. Data, 18, 201–213, 2026', fontsize=10)
                    page.insert_text((45, 58), 'https://doi.org/10.5194/essd-18-201-2026', fontsize=10)
                    center(140, [('Intercomparison of Climate Archives', 'hebo', 18, 0)])
                    center(166, [('Ada Jones', 'tibo', 10, 0), ('1', 'tiro', 7.4, 3.6),
                                 (' and Bruno Wang', 'tibo', 10, 0),
                                 ('3' if case == 'wrong-author' else '2', 'tiro', 7.4, 3.6)])
                    center(180, [('1', 'tiro', 7.4, 3.6),
                                 ('Department of Earth Science, Sample University, Range City', 'tiro', 10, 0)])
                    center(265 if case == 'after-abstract' else 198,
                           [('2', 'tiro', 10, 0) if case == 'ordinary-number' else ('2', 'tiro', 7.4, 3.6),
                            ('Sample eScience Center, 4040 RB Coast City, Northland', 'tiro', 10, 0)])
                    center(216, [('Correspondence: Ada Jones (ada@example.test)', 'tiro', 10, 0)])
                    page.insert_text((60, 239), 'Abstract. University observations support this study.',
                                     fontname='tiro', fontsize=10)
                    page.insert_text((60, 285), '2 Center studies are useful for comparison.',
                                     fontname='tiro', fontsize=10)
                    document.save(source)

                plan = extract_layout(source, paragraph=True)
                legacy = extract_layout(source, paragraph=True, publisher_layout=4)
                for expected, revision in ((plan, 5), (legacy, 4)):
                    self.assertEqual(expected['publisher_layout_revision'], revision)
                    self.assertEqual(expected['journal']['family'], 'copernicus')
                    plan_file = source.with_suffix('.json')
                    save_json(plan_file, expected)
                    loaded, _ = load_plan(source, plan_file, paragraph=True)
                    self.assertEqual(loaded, expected)
                for candidate in (plan, legacy):
                    kinds = {key: next(b['kind'] for b in candidate['blocks'] if key in b['text'])
                             for key in ('eScience Center, 4040 RB', 'Center studies are useful',
                                         'Abstract. University observations')}
                    expected = 'preserve' if candidate is plan and case == 'complete' else 'body'
                    self.assertEqual(kinds, {'eScience Center, 4040 RB': expected,
                                             'Center studies are useful': 'body',
                                             'Abstract. University observations': 'body'})
                    units = units_from_plan(candidate, paragraph=True)
                    self.assertEqual(any('Center, 4040 RB' in u['source'] for u in units),
                                     expected == 'body')
