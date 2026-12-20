"""将自动保留框里的相邻源字形变化与保留内容损坏区分开。"""

import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.safe_text import page_pixels, region_pixels, verify_adjacent_text_erasure
from paperlocale.text_filter import apply_text_redactions


class AdjacentTextErasureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / 'original.pdf'

        self.original = fitz.open()
        self.addCleanup(self.original.close)
        page = self.original.new_page(width=160, height=160)
        page.insert_font(fontname='Body', fontbuffer=fitz.Font('tiro').buffer)
        page.insert_text((45, 50), 'g', fontsize=9, fontname='Body')
        page.insert_text((25, 59), 'Retained original block', fontsize=8, fontname='Body')
        page.parent.save(self.source)

        # 原 g 的下行笔画在第二行字框里，实际保留墨迹开始得更靠下。
        lines = [line for block in page.get_text('rawdict')['blocks'] for line in block['lines']]
        editable, retained = ({'page': 1, 'rect': line['bbox'], 'chars': [
            {'text': char['c'], 'rect': char['bbox'], 'origin': char['origin']}
            for span in line['spans'] for char in span['chars']]} for line in lines)
        self.editable = [editable]
        self.protected = {**retained, 'kind': 'preserve', 'parts': [retained]}

        self.cleaned = fitz.open(self.source)
        self.addCleanup(self.cleaned.close)
        page = self.cleaned[0]
        page.add_redact_annot(fitz.Rect(45, 49, 49.5, 50), fill=False, cross_out=False)
        apply_text_redactions(page)
        self.assertEqual(self.cleaned[0].get_text(), 'Retained original block\n')

    def matches(self, written, *, reference=None, protected=None, editable=None):
        return verify_adjacent_text_erasure(
            self.source, self.original[0], reference if reference is not None else self.cleaned[0],
            written, protected if protected is not None else self.protected,
            editable if editable is not None else self.editable)

    def test_accepts_only_removal_of_adjacent_source_ink(self):
        rect = self.protected['rect']
        self.assertNotEqual(region_pixels(page_pixels(self.original[0]), rect),
                            region_pixels(page_pixels(self.cleaned[0]), rect))
        self.assertTrue(self.matches(self.cleaned[0]))
        self.assertFalse(self.matches(self.cleaned[0], editable=[]))
        self.assertFalse(self.matches(self.cleaned[0], protected={**self.protected, 'kind': 'table'}))

    def test_rejects_new_ink_even_inside_the_removed_glyph_footprint(self):
        for x, y, size in ((45.2, 51.6, 1.2), (55, 57, 5)):
            with self.subTest(x=x, y=y), fitz.open(stream=self.cleaned.tobytes()) as candidate:
                candidate[0].insert_text((x, y), 'X', fontsize=size)
                self.assertFalse(self.matches(candidate[0]))

    def test_rejects_moved_recolored_or_deleted_retained_text(self):
        needle = b'25 101 TD'
        actions = {'move': b'25.5 101 TD', 'recolor': b'25 101 TD 1 0 0 rg', 'delete': None}
        unchanged = region_pixels(page_pixels(self.cleaned[0]), self.protected['rect'])
        for name, target in actions.items():
            with self.subTest(name=name), fitz.open(stream=self.cleaned.tobytes()) as changed:
                [ref] = [ref for ref in changed[0].get_contents() if needle in changed.xref_stream(ref)]
                previous = changed.xref_stream(ref)
                if target is None:
                    start, _, suffix = previous.partition(needle)
                    _, _, rest = suffix.partition(b'TJ')
                    replacement = start + needle + rest
                else:
                    replacement = previous.replace(needle, target)
                changed.update_stream(ref, replacement)
                changed_pixels = region_pixels(page_pixels(changed[0]), self.protected['rect'])
                self.assertNotEqual(unchanged, changed_pixels)
                self.assertFalse(self.matches(changed[0]))
                # 清理层若已有受保护字符错误，候选与清理层相同也不通过。
                self.assertFalse(self.matches(changed[0], reference=changed[0]))


class TableCaptionEdgeTests(unittest.TestCase):
    def test_only_verified_caption_ink_can_disappear_from_a_colored_table_edge(self):
        with tempfile.TemporaryDirectory() as directory, fitz.open() as original:
            source = Path(directory) / 'table.pdf'
            page = original.new_page(width=180, height=160)
            page.draw_rect(fitz.Rect(18, 24, 162, 117), color=None, fill=(.8, .9, .95))
            page.draw_line((18, 62), (162, 62), color=(0, 0, 0), width=1)
            page.insert_font(fontname='Body', fontbuffer=fitz.Font('tiro').buffer)
            page.insert_text((25, 50), 'Table 1. g', fontsize=9, fontname='Body')
            page.insert_text((25, 74), 'Mean 24.5', fontsize=9, fontname='Body')
            original.save(source)
            line = page.get_text('rawdict')['blocks'][0]['lines'][0]
            chars = [{'text': c['c'], 'rect': c['bbox'], 'origin': c['origin']}
                     for span in line['spans'] for c in span['chars']]
            caption = {'id': 'caption', 'page': 1, 'kind': 'caption',
                       'text': 'Table 1. g', 'rect': line['bbox']}
            editable = [{'page': 1, 'rect': line['bbox'], 'chars': chars,
                         'source_block': 'caption'}]
            protected = {'page': 1, 'rect': [18, 50.8, 162, 117], 'kind': 'table'}
            with fitz.open(source) as cleaned:
                reference = cleaned[0]
                reference.add_redact_annot(fitz.Rect(24, 49, 112, 50), fill=False, cross_out=False)
                apply_text_redactions(reference)

                def checked(candidate, *, clean=reference, captions=(caption,)):
                    return verify_adjacent_text_erasure(source, page, clean, candidate,
                                                        protected, editable, captions=captions)

                self.assertNotEqual(region_pixels(page_pixels(page), protected['rect']),
                                    region_pixels(page_pixels(reference), protected['rect']))
                self.assertTrue(checked(reference))
                self.assertFalse(checked(reference, captions=()))
                reference.insert_text((26, 73), 'X', fontsize=8)
                self.assertFalse(checked(reference, clean=reference))


if __name__ == '__main__':
    unittest.main()
