"""固定行内字形相邻的句号与移动后的原生内部链接。"""
from io import BytesIO
import unittest

import pymupdf as fitz
from pypdf import PdfReader

from paperlocale.paragraph_layout import fit_paragraph, links_equal, relocate_links


class AnchoredPeriodTests(unittest.TestCase):
    def setUp(self):
        self.face = fitz.Font('china-s')
        self.frame = {'page': 1, 'rect': [0, 0, 101, 26], 'size': 10,
                      'bold': False, 'leading': 12, 'weight': 1, 'indent': 0}
        self.unit = {'id': 'anchored-period', 'source': '{v0}. More words.',
                     'anchors': [{'text': '[A]', 'ink': [0, 1, 95, 8], 'body_baseline': 8}],
                     'frames': [self.frame]}

    def test_period_visible_within_original_column_and_ends_the_line(self):
        anchor, period, continuation = fit_paragraph(self.unit, '{v0}。后文', self.face, 10, None)
        self.assertEqual([anchor['target'], period['target'], continuation['target']], ['{v0}', '。', '后文'])
        self.assertEqual(anchor['baseline'], period['baseline'])
        self.assertGreater(continuation['baseline'], period['baseline'])
        self.assertGreater(period['origin_x'] + self.face.text_length('。', fontsize=10), self.frame['rect'][2])
        self.assertLess(period['origin_x'], period['rect'][0])
        self.assertIn(fitz.Rect(period['rect']), fitz.Rect(self.frame['rect']))

    def test_period_rejects_clipped_ink_and_protected_obstacle(self):
        for change in ({'rect': [0, 0, 98, 26]}, {'obstacles': [[97, 0, 98, 26]]}):
            with self.subTest(change=change):
                unit = {**self.unit, 'frames': [{**self.frame, **change}]}
                with self.assertRaisesRegex(ValueError, '完整译文无法放入段落框'):
                    fit_paragraph(unit, '{v0}。后文', self.face, 10, None)

    def test_other_punctuation_keeps_its_advance(self):
        # 栏边给逗号墨迹足够空间，但它仍必须按原进宽排版。
        unit = {**self.unit, 'frames': [{**self.frame, 'rect': [0, 0, 102, 26]}]}
        with self.assertRaisesRegex(ValueError, '完整译文无法放入段落框'):
            fit_paragraph(unit, '{v0}，后文', self.face, 10, None)


class NativeNamedLinkTests(unittest.TestCase):
    def test_moved_dest_keeps_pdf_string_bytes_and_existing_action_kinds(self):
        name = b'\xfe\xff' + 'quoted(例)\\test\ufeff\r漢'.encode('utf-16-be')
        literal = '(' + ''.join(f'\\{byte:03o}' for byte in name) + ')'
        with fitz.open() as seed:
            page = seed.new_page(width=200, height=200)
            dest = seed.get_new_xref()
            action = seed.get_new_xref()
            seed.update_object(dest, f'<< /Type /Annot /Subtype /Link /Rect [10 170 40 180] /Dest {literal} >>')
            seed.update_object(action, '<< /Type /Annot /Subtype /Link /Rect [70 170 100 180] '
                               '/A << /S /GoTo /D (ordinary-named-target) >> >>')
            seed.xref_set_key(page.xref, 'Annots', f'[{dest} 0 R {action} 0 R]')
            page.insert_link({'kind': fitz.LINK_GOTOR, 'from': fitz.Rect(130, 20, 160, 30),
                              'file': 'external.pdf', 'page': 0, 'to': fitz.Point(0, 0), 'zoom': 0.0})
            page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(10, 100, 40, 110),
                              'uri': 'https://example.org/station'})
            data = seed.tobytes()
        placements = [{'page': 1, 'shift': [0, 30], 'inline_anchor': {
            'page': 1, 'ink': [x, 20, x + 30, 30], 'glyphs': [{'rect': [x, 21, x + 30, 29]}]}}
                      for x in (10, 70, 130)]

        with fitz.open(stream=data, filetype='pdf') as source, fitz.open(stream=data, filetype='pdf') as output:
            expected = relocate_links(output, source, placements)
            written = output.tobytes(garbage=1)

        with fitz.open(stream=written, filetype='pdf') as result:
            actual = result[0].get_links()
            self.assertTrue(links_equal(expected[1], actual))
            self.assertEqual({tuple(link['from']) for link in actual}, {
                (10, 51, 40, 59), (70, 51, 100, 59), (130, 51, 160, 59), (10, 100, 40, 110)})
            links = {link['from'].x0: link for link in actual if link['from'].y0 == 51}
            reader = PdfReader(BytesIO(written))
            native = reader.get_object(links[10]['xref'])
            self.assertEqual(links[10]['kind'], fitz.LINK_NAMED)
            self.assertEqual(native.raw_get('/Dest').original_bytes, name)
            self.assertNotIn('/A', native)
            named_action = reader.get_object(links[70]['xref'])
            self.assertNotIn('/Dest', named_action)
            self.assertEqual(named_action['/A']['/S'], '/GoTo')
            self.assertEqual(named_action['/A']['/D'], 'ordinary-named-target')
            remote_action = reader.get_object(links[130]['xref'])
            self.assertNotIn('/Dest', remote_action)
            self.assertEqual(remote_action['/A']['/S'], '/GoToR')
