"""原生跨页图注仅在前一页有确切的同号图形和独立图号时脱离粗页脚框。"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf as fitz

from paperlocale.paragraph_layout import links_equal
from paperlocale.safe_text import prepare_source_layer, safe_erase_rectangles
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


def source_case(path, *, number=5, bold=True, figure=True, competing_formula=False):
    with fitz.open() as doc:
        first = doc.new_page()
        first.draw_rect(fitz.Rect(48, 100, 512, 628), color=(0, 0, 1), fill=(.5, .7, .9))
        first.insert_text((244, 649), 'Figure 5.', fontsize=8, fontname='hebo')
        second = doc.new_page()
        label = f'Figure {number}.'
        face = 'hebo' if bold else 'helv'
        second.insert_text((31, 680), label, fontsize=8, fontname=face)
        x = 31 + fitz.Font(face).text_length(label, 8) + 2
        second.insert_text((x, 680), 'Temporal response across climate regions.', fontsize=8)
        second.insert_text((31, 690), 'The second line follows measured fluxes.', fontsize=8)
        second.insert_text((31, 760), 'PUBLISHER 2 OF 2', fontsize=8)
        second.insert_link({'from': fitz.Rect(31, 751, 105, 763), 'kind': fitz.LINK_URI,
                            'uri': 'https://example.test/publisher'})
        doc.save(path)

    regions = [
        {'page': 1, 'kind': 'figure_caption', 'rect': [242, 639, 282, 653]},
        {'page': 2, 'kind': 'abandon', 'rect': [28, 669, 580, 767]},
    ]
    if figure:
        regions.append({'page': 1, 'kind': 'figure', 'rect': [48, 100, 512, 628]})
    if competing_formula:
        regions.append({'page': 2, 'kind': 'isolate_formula', 'rect': [32, 670, 65, 685]})
    return regions


class FigureCaptionContinuationTests(unittest.TestCase):
    def test_split_caption_leaves_previous_figure_footer_and_link_unchanged(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'source.pdf'
            regions = source_case(source)
            plan = extract_layout(source, regions, paragraph=True)
            caption, = [b for b in plan['blocks'] if b['page'] == 2 and b['kind'] == 'caption']
            self.assertIn('The second line follows measured fluxes.', caption['text'])
            self.assertEqual(plan['figure_caption_continuation_revision'], 1)
            translated, = [u for u in units_from_plan(plan, paragraph=True) if u['source'].startswith(
                'Figure 5. Temporal response')]
            self.assertTrue(translated['caption'])
            self.assertEqual([b['kind'] for b in plan['blocks'] if b['text'] == 'PUBLISHER 2 OF 2'],
                             ['header-footer'])

            protected = plan['protected_regions']
            editable = caption['parts']
            erase_regions = safe_erase_rectangles(editable, protected, source)
            cleaned = prepare_source_layer(source, editable, protected, erase_regions)
            with fitz.open(source) as a, fitz.open(stream=cleaned, filetype='pdf') as b:
                self.assertEqual(a[0].get_pixmap().samples, b[0].get_pixmap().samples)
                self.assertEqual(b[1].get_text().strip(), 'PUBLISHER 2 OF 2')
                footer = fitz.Rect(28, 745, 580, 769)
                self.assertEqual(a[1].get_pixmap(clip=footer).samples, b[1].get_pixmap(clip=footer).samples)
                self.assertTrue(links_equal(a[1].get_links(), b[1].get_links()))

            old = extract_layout(source, regions, paragraph=True, figure_caption_continuations=False)
            self.assertNotIn('figure_caption_continuation_revision', old)
            self.assertTrue(any(b['page'] == 2 and b['kind'] == 'header-footer'
                                and b['text'].startswith('Figure 5.') for b in old['blocks']))
            for label, version in [('legacy', old), ('current', plan)]:
                path = root/f'{label}.json'
                save_json(path, version)
                self.assertEqual(load_plan(source, path, regions, paragraph=True)[0], version)

    def test_uncorroborated_caption_and_formula_remain_protected(self):
        for options in ({'number': 8}, {'figure': False}, {'bold': False}, {'competing_formula': True}):
            with self.subTest(options=options), TemporaryDirectory() as directory:
                source = Path(directory)/'source.pdf'
                regions = source_case(source, **options)
                plan = extract_layout(source, regions, paragraph=True)
                self.assertFalse(any(b['page'] == 2 and b['kind'] == 'caption' for b in plan['blocks']))


if __name__ == '__main__':
    unittest.main()
