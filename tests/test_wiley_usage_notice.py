from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.source_layout import extract_layout


_PORTAL = 'Wiley Online Library'
_HOST = 'onlinelibrary.wiley.com'
_TERMS = 'Terms and Conditions'
_LICENSE = 'Creative Commons License'
_OPEN_ACCESS = 'OA articles'
_SEPARATOR = 'See the '
_NOTICE = (
    f'12345678, 2042, 7, Downloaded from https://{_HOST}/doi/10.9999/synthetic-note '
    f'by Example Lab, {_PORTAL} on [14/03/2042]. {_SEPARATOR}{_TERMS} '
    f'(https://{_HOST}/terms-and-conditions) on {_PORTAL} for rules of use; '
    f'{_OPEN_ACCESS} are governed by the applicable {_LICENSE}'
)


def _draw_notice(page, x, notice):
    # 两个原生 PDF 文字跨度拼成一条竖排行，重现从 PDF 重建声明的边界。
    first, second = notice.split(_SEPARATOR, 1)
    size = 4.8
    page.insert_text((x, 10), first.rstrip(), fontsize=size, rotate=270)
    next_origin = 10 + fitz.get_text_length(first, fontname='helv', fontsize=size)
    page.insert_text((x, next_origin), _SEPARATOR + second, fontsize=size, rotate=270,
                     color=(.25, .25, .25))



class WileyUsageNoticeTests(unittest.TestCase):
    def test_verified_rotated_notice_stays_in_place_without_identifiable_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'notice.pdf'
            with fitz.open() as document:
                page = document.new_page(width=612, height=792)
                page.insert_text((47, 90), 'Field observations began in spring.', fontsize=10)
                _draw_notice(page, 600, _NOTICE)
                rotated, = [line for block in page.get_text('rawdict')['blocks']
                            for line in block.get('lines', ()) if tuple(line['dir']) == (0, 1)]
                self.assertEqual(len(rotated['spans']), 2)
                document.save(source)
            current = extract_layout(source, paragraph=True)
            legacy = extract_layout(source, paragraph=True, journal_rules_version=3)
            for plan, expected in ((current, 'preserve'), (legacy, 'review')):
                self.assertEqual(plan['journal']['family'], 'generic')
                notice, = (b for b in plan['blocks'] if b['text'].startswith('12345678,'))
                self.assertEqual(notice['kind'], expected)
                self.assertTrue(notice['text'].endswith('Creative Commons License'))
                self.assertTrue(any(b['text'].startswith('Field observations') and b['kind'] == 'body'
                                    for b in plan['blocks']))

    def test_wiley_words_alone_or_a_line_inside_the_page_are_not_publication_evidence(self):
        for x, text in (
                (450, _NOTICE),
                (600, _NOTICE.replace('onlinelibrary.wiley.com', 'reading.example.net')),
                (600, _NOTICE.replace('Creative Commons License', 'conditions under review'))):
            with self.subTest(position=x), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'other-vertical-text.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=612, height=792)
                    page.insert_text((47, 90), 'Field observations began in spring.', fontsize=10)
                    _draw_notice(page, x, text)
                    document.save(source)
                plan = extract_layout(source, paragraph=True)
                notice, = (b for b in plan['blocks'] if b['text'].startswith('12345678,'))
                self.assertEqual(notice['kind'], 'review')
