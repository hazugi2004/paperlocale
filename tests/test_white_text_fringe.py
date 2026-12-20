"""边缘透明度量化为零时，仍以原生待译字形核验白底 RGB。"""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from PIL import Image
import pymupdf as fitz

from paperlocale.font_geometry import source_anchor_masks
from paperlocale.source_layout import verify_unchanged


def _overhang_font():
    """自造有负侧承的尖角字形，原页面一处边缘为 RGB 254、alpha 0。"""
    names = ['.notdef', 'f', 'p']
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({ord('f'): 'f', ord('p'): 'p'})
    outlines = {}
    for name in names:
        pen = TTGlyphPen(None)
        if name != '.notdef':
            pen.moveTo((-230, -175))
            pen.lineTo((170, -120))
            pen.lineTo((320, 720))
            pen.lineTo((130, 655))
            pen.closePath()
        outlines[name] = pen.glyph()
    builder.setupGlyf(outlines)
    builder.setupHorizontalMetrics({name: (550, -230) for name in names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({'familyName': 'TestFringe', 'styleName': 'Regular'})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    builder.setupPost()
    data = BytesIO()
    builder.save(data)
    return data.getvalue()


class WhiteTextFringeTests(unittest.TestCase):
    pixel = (16, 19)
    pixel_box = (8, 9.5, 8.5, 10)

    def _write(self, path, *, glyph=False, fixed_overlap=False, background=None, intrusion=False):
        with fitz.open() as doc:
            page = doc.new_page(width=40, height=40)
            if background is not None:
                page.draw_rect(page.rect, color=None, fill=background)
            if glyph:
                page.insert_font(fontname='TestFringe', fontbuffer=_overhang_font())
                page.insert_text((10, 10), 'f', fontname='TestFringe', fontsize=10,
                                 render_mode=3 if fixed_overlap else 0)
                if fixed_overlap:
                    page.insert_text((10, 10), 'p', fontname='TestFringe', fontsize=10)
            if intrusion:
                page.draw_rect(self.pixel_box, color=None, fill=(.5, .5, .5))
            doc.save(path)

    def _edits(self, source):
        with fitz.open(source) as doc:
            char = doc[0].get_text('rawdict')['blocks'][0]['lines'][0]['spans'][0]['chars'][0]
        return [{'page': 1, 'rect': (10, 0, 20, 16), 'chars': [
            {'text': char['c'], 'origin': char['origin'], 'rect': char['bbox']},
        ]}]

    def _pixel(self, path):
        with fitz.open(path) as doc:
            p = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
        return Image.frombytes('RGB', (p.width, p.height), p.samples).getpixel(self.pixel)

    def test_original_rgb_proves_text_erasure_but_extra_candidate_ink_fails(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, clean, intrusive = (root / name for name in ('source.pdf', 'clean.pdf', 'intrusive.pdf'))
            self._write(source, glyph=True)
            self._write(clean)
            self._write(intrusive, intrusion=True)
            editable = self._edits(source)
            transparent, _ = source_anchor_masks(source, editable, scale=2)
            self.assertEqual(0, transparent[1].getpixel(self.pixel))
            self.assertEqual((254, 254, 254), self._pixel(source))
            self.assertEqual((255, 255, 255), self._pixel(clean))
            self.assertTrue(verify_unchanged(source, clean, editable)['pages'][0]['outside_pixels_equal'])
            with self.assertRaisesRegex(ValueError, '正文区域外像素改变'):
                verify_unchanged(source, intrusive, editable)

    def test_background_paths_fixed_text_and_unmatched_replay_still_fail(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, clean = root / 'source.pdf', root / 'clean.pdf'
            self._write(source, glyph=True)
            self._write(clean)
            editable = self._edits(source)
            with self.assertRaisesRegex(ValueError, '正文区域外像素改变'):
                verify_unchanged(source, clean, [])
            # 即使 RGB 绝对差只有 1，原字形重放也必须能复现该像素。
            def no_fringe(*args, **kwargs):
                images, supported = source_anchor_masks(*args, **kwargs)
                if kwargs.get('on_white'):
                    images[1].putpixel(self.pixel, (255, 255, 255))
                return images, supported

            with patch('paperlocale.font_geometry.source_anchor_masks', side_effect=no_fringe):
                with self.assertRaisesRegex(ValueError, '正文区域外像素改变'):
                    verify_unchanged(source, clean, editable)

            for color in ((1., 1., 1.), (.65, .83, .96)):
                with self.subTest(source_background=color):
                    backed, target = root / 'backed.pdf', root / 'target.pdf'
                    self._write(backed, glyph=True, background=color)
                    self._write(target, background=color)
                    with self.assertRaisesRegex(ValueError, '正文区域外像素改变'):
                        verify_unchanged(backed, target, self._edits(backed))

    def test_identical_replay_does_not_hide_same_position_fixed_ink(self):
        """不可见待译字与固定字共享轮廓，白底重放吻合也不能放行。"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, clean = root / 'source.pdf', root / 'clean.pdf'
            self._write(source, glyph=True, fixed_overlap=True)
            self._write(clean)
            editable = self._edits(source)
            self.assertEqual('f', editable[0]['chars'][0]['text'])
            replay, _ = source_anchor_masks(source, editable, scale=2, on_white=True)
            self.assertEqual((254, 254, 254), self._pixel(source))
            self.assertEqual(self._pixel(source), replay[1].getpixel(self.pixel))
            with self.assertRaisesRegex(ValueError, '正文区域外像素改变'):
                verify_unchanged(source, clean, editable)
