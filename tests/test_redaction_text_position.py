"""Recover native protected line positions without restoring erased text."""

import shutil
import subprocess
import unittest

import pymupdf as fitz

from paperlocale.safe_text import page_pixels, region_pixels
from paperlocale.source_watermarks import set_page_stream
from paperlocale.text_filter import apply_text_redactions
from paperlocale.vector_precision import restore_redaction_text_positions


class RedactionTextPositionTests(unittest.TestCase):
    table = {'page': 1, 'kind': 'table', 'rect': [270, 151, 360, 170]}
    editable = {'page': 1, 'rect': [15, 84, 180, 106]}
    source_x = b'279.12493896484375'
    rewritten_x = b'279.125'
    array = b'[(P) -300 <D0> -300 (B)] TJ'

    def documents(self, *, x=None, array=None, dependency=False):
        source, cleaned = fitz.open(), fitz.open()
        self.addCleanup(source.close)
        self.addCleanup(cleaned.close)
        page = source.new_page(width=560, height=700)
        font = page.insert_font(fontname='tiro')
        source.xref_set_key(font, 'Encoding', '/MacRomanEncoding')
        body = b'BT /tiro 10 Tf 1 0 0 1 20 600 Tm (Source body was removed) Tj ET\n'
        table = (b'BT /tiro 16 Tf 1 0 0 1 ' + self.source_x + b' 535 Tm '
                 b'[(P) -300 (\xd0) -300 (B)] TJ')
        if dependency:
            table += b' (Dependent) Tj'
        set_page_stream(page, body + table + b' 0 -20 TD (Next row) Tj ET')
        cleaned.insert_pdf(source)
        target = cleaned[0]
        target.add_redact_annot(fitz.Rect(self.editable['rect']), fill=False, cross_out=False)
        apply_text_redactions(target)
        self.assertNotIn('Source body was removed', target.get_text())
        # 使用可重复的拟定清除结果复现单精度舍入。坐标位于 144 dpi 字形取样
        # 边界两侧，相差两个 float32 ULP；十六进制和括号字符串编码同一个字节。
        content = (table.replace(self.source_x, self.rewritten_x if x is None else x)
                   .replace(b'[(P) -300 (\xd0) -300 (B)] TJ', self.array if array is None else array))
        set_page_stream(target, content + b' 0 -20 TD (Next row) Tj ET')
        return source, cleaned

    def repair(self, source, cleaned, *, excluded=()):
        return restore_redaction_text_positions(source, cleaned,
                                                [self.editable, *excluded], [self.table], [self.editable])

    def protected_pixels(self, doc):
        return region_pixels(page_pixels(doc[0]), self.table['rect'])

    def test_repair_preserves_original_glyphs_and_following_line_position(self):
        source, cleaned = self.documents()
        self.assertNotEqual(self.protected_pixels(source), self.protected_pixels(cleaned))
        text = cleaned[0].get_text()
        original_following = [glyph for span in cleaned[0].get_texttrace() for glyph in span['chars']
                              if glyph[2][1] == 185]
        self.assertTrue(original_following)
        self.assertEqual(self.repair(source, cleaned), [1])
        self.assertEqual(self.protected_pixels(source), self.protected_pixels(cleaned))
        self.assertIn(self.array, cleaned[0].read_contents())
        self.assertIn('P – B', text)
        self.assertEqual(text, cleaned[0].get_text())
        following = [glyph for span in cleaned[0].get_texttrace() for glyph in span['chars']
                     if glyph[2][1] == 185]
        self.assertEqual(following, original_following)
        self.assertEqual(self.repair(source, cleaned), [])

    @unittest.skipUnless(shutil.which('pdftotext'), 'Poppler pdftotext is unavailable')
    def test_poppler_extracts_cleaned_text_without_the_erased_phrase(self):
        source, cleaned = self.documents()
        before = cleaned.tobytes(garbage=1)
        self.assertEqual(self.repair(source, cleaned), [1])
        for mode in ('-layout', '-raw'):
            with self.subTest(mode=mode):
                def extract(data):
                    result = subprocess.run(['pdftotext', mode, '-', '-'], input=data,
                                            capture_output=True, check=True)
                    return ' '.join(result.stdout.decode().split())

                self.assertIn('Source body was removed', extract(source.tobytes(garbage=1)))
                expected = extract(before)
                self.assertIn('P–B', expected.replace(' ', ''))
                self.assertNotIn('Source body was removed', expected)
                self.assertEqual(extract(cleaned.tobytes(garbage=1)), expected)

    def test_moved_text_changed_font_and_spacing_are_unchanged(self):
        cases = (
            {'x': b'279.625'},
            {'array': self.array.replace(b'-300', b'-301', 1)},
            {'array': self.array.replace(b'<D0>', b'<D1>')},
            {'dependency': True},
        )
        for fixture in cases:
            with self.subTest(fixture=fixture):
                source, cleaned = self.documents(**fixture)
                before = cleaned[0].read_contents()
                self.assertEqual(self.repair(source, cleaned), [])
                self.assertEqual(cleaned[0].read_contents(), before)

        source, cleaned = self.documents()
        font = cleaned[0].get_fonts()[0][0]
        cleaned.xref_set_key(font, 'Encoding', '/WinAnsiEncoding')
        before = cleaned[0].read_contents()
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(cleaned[0].read_contents(), before)

    def test_protected_text_overlapping_writable_text_is_unchanged(self):
        source, cleaned = self.documents()
        before = cleaned[0].read_contents()
        excluded = {'page': 1, 'rect': [278, 151, 305, 169]}
        self.assertEqual(self.repair(source, cleaned, excluded=[excluded]), [])
        self.assertEqual(cleaned[0].read_contents(), before)

    def test_two_source_arrays_near_the_same_target_are_ambiguous(self):
        source, cleaned = self.documents()
        page = source[0]
        duplicate = b'\nBT /tiro 16 Tf 1 0 0 1 279.124969482421875 535 Tm ' + self.array + b' ET'
        set_page_stream(page, page.read_contents() + duplicate)
        before = cleaned[0].read_contents()
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(cleaned[0].read_contents(), before)

    def test_failed_pixel_proof_restores_the_previous_content_reference(self):
        source, cleaned = self.documents()
        page = cleaned[0]
        page.draw_rect(fitz.Rect(335, 155, 350, 163), color=None, fill=(0, 0, 0))
        before = page.read_contents()
        reference = cleaned.xref_get_key(page.xref, 'Contents')
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(cleaned.xref_get_key(page.xref, 'Contents'), reference)
        self.assertEqual(page.read_contents(), before)


class ZeroLeadingRedactionTests(unittest.TestCase):
    editable = {'page': 1, 'rect': [15, 84, 180, 106]}
    formula = {'page': 1, 'kind': 'formula', 'rect': [93, 135, 148, 162]}
    array = b'[(=) -200 (-)] TJ'
    body = b'BT /helv 10 Tf 20 200 Td (Source body was removed) Tj ET\n'

    def documents(self, *, leading=b'0', reset=b'T*', array=None):
        source, cleaned = fitz.open(), fitz.open()
        self.addCleanup(source.close)
        self.addCleanup(cleaned.close)
        page = source.new_page(width=300, height=300)
        page.insert_font(fontname='helv')
        formula = (b'BT /helv 10 Tf ' + leading + b' TL 100 150 Td (=) Tj 1 Tc -1 Tw '
                   + reset + b' ' + (array or self.array) + b' ET')
        set_page_stream(page, self.body + formula)
        cleaned.insert_pdf(source)
        target = cleaned[0]
        target.add_redact_annot(fitz.Rect(self.editable['rect']), fill=False, cross_out=False)
        apply_text_redactions(target)
        self.assertNotIn('Source body was removed', target.get_text())
        return source, cleaned

    def repair(self, source, cleaned, *, extra_edits=()):
        return restore_redaction_text_positions(source, cleaned, [self.editable, *extra_edits],
                                                [self.formula], [self.editable], before_verify_page=1)

    def test_restores_exact_source_pixels_and_keeps_tj_kerning_and_erased_body(self):
        source, cleaned = self.documents()
        expected = region_pixels(page_pixels(source[0]), self.formula['rect'])
        self.assertNotEqual(expected, region_pixels(page_pixels(cleaned[0]), self.formula['rect']))
        before = cleaned[0].read_contents()
        self.assertNotIn(b'T*', before)
        self.assertEqual(self.repair(source, cleaned), [1])
        after = cleaned[0].read_contents()
        self.assertEqual(after.replace(b'\n0 0 Td\n', b''), before)
        self.assertEqual(after.count(b'\n0 0 Td\n'), 1)
        self.assertIn(b'-200', after)
        self.assertEqual(region_pixels(page_pixels(cleaned[0]), self.formula['rect']), expected)
        self.assertNotIn('Source body was removed', cleaned[0].get_text())
        self.assertEqual(self.repair(source, cleaned), [])

    def test_legal_kerning_without_zero_leading_reset_stays_unchanged(self):
        source, cleaned = self.documents(reset=b'')
        before = cleaned[0].read_contents()
        self.assertIn(b'-200', before)
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(cleaned[0].read_contents(), before)

    def test_nonzero_leading_does_not_become_a_same_line_reset(self):
        source, cleaned = self.documents(leading=b'8')
        page = cleaned[0]
        # 即使候选遗失了非零行距的移动，也不能按同行重置补写。
        set_page_stream(page, b'BT /helv 10 Tf 8 TL 100 150 Td (=) Tj 1 Tc -1 Tw ' + self.array + b' ET')
        before = page.read_contents()
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(page.read_contents(), before)

    def test_changed_codes_or_kerning_cannot_borrow_reset_proof(self):
        for original, changed in ((b'-200', b'-210'), (b'(-)', b'(+)')):
            with self.subTest(changed=changed):
                source, cleaned = self.documents()
                page = cleaned[0]
                before = page.read_contents()
                if original == b'(-)' and original not in before:
                    original, changed = b'<2d>', b'<2b>'
                self.assertIn(original, before)
                changed_bytes = before.replace(original, changed)
                set_page_stream(page, changed_bytes)
                self.assertEqual(self.repair(source, cleaned), [])
                self.assertEqual(page.read_contents(), changed_bytes)

    def test_writing_overlap_or_failed_pixels_preserves_the_candidate(self):
        source, cleaned = self.documents()
        page = cleaned[0]
        before = page.read_contents()
        overlap = {'page': 1, 'rect': [102, 143, 107, 151]}
        self.assertEqual(self.repair(source, cleaned, extra_edits=[overlap]), [])
        self.assertEqual(page.read_contents(), before)

        page.draw_rect(fitz.Rect(101, 145, 105, 149), color=None, fill=(0, 0, 0))
        before = page.read_contents()
        reference = cleaned.xref_get_key(page.xref, 'Contents')
        self.assertEqual(self.repair(source, cleaned), [])
        self.assertEqual(page.read_contents(), before)
        self.assertEqual(cleaned.xref_get_key(page.xref, 'Contents'), reference)


if __name__ == '__main__':
    unittest.main()
