"""用自造嵌套插图检查原图对象、子图标题与正文删除框。"""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image
import pymupdf as fitz

from paperlocale.safe_text import separate_caption_edges
from paperlocale.text_filter import apply_text_redactions


def figure_document():
    # 小数平移、非整数裁剪原点、先缩放再平移可触发 MuPDF 合并 cm
    # 后的设备舍入差异。图像和文字完全自造，不含期刊论文片段。
    with fitz.open() as image_doc, fitz.open() as figure_doc, fitz.open() as output:
        panel = image_doc.new_page(width=542, height=304)
        image = BytesIO()
        Image.new('RGB', (5, 8), (70, 95, 135)).save(image, format='PNG')
        panel.insert_image((105.31, 3.04, 418.26, 215.21), stream=image.getvalue(),
                           keep_proportion=False)
        panel.insert_text((120, 240), 'Axis')
        panel.draw_line((99.17, 75.5), (412.12, 254.3), color=(1, .3, 0), width=.51)
        # 只在子图资源中生效的默认色空间能检出对子图的重新编码。
        resources = int(image_doc.xref_get_key(panel.xref, 'Resources')[1].split()[0])
        image_doc.xref_set_key(resources, 'ColorSpace',
            '<< /DefaultRGB [/CalRGB << /WhitePoint [.95047 1 1.08883] /Gamma [2 1 1] >>] >>')
        figure = figure_doc.new_page(width=517, height=583)
        figure.show_pdf_page(figure.rect, image_doc, 0, keep_proportion=False)
        figure_doc.xref_set_key(figure.get_xobjects()[0][0], 'Matrix', '[1 0 0 1 0 0]')
        figure_doc.update_stream(figure.get_contents()[0],
            b'q 0.43813 0 0 0.43813 -7.13529 269.27578 cm /fzFrm0 Do Q')
        figure.insert_text((16, 25), 'Panel title')
        page = output.new_page(width=612.283, height=802.205)
        page.show_pdf_page(page.rect, figure_doc, 0, keep_proportion=False)
        output.xref_set_key(page.get_xobjects()[0][0], 'Matrix', '[1 0 0 1 0 0]')
        output.update_stream(page.get_contents()[0],
            b'1 0 0 1 54.992 149.388 cm q 0.97452 0 0 0.97452 0 0 cm '
            b'q 1 0 0 1 -1.279 0 cm /fzFrm0 Do Q Q 1 0 0 1 -54.992 -149.388 cm')
        page.insert_text((50, 720), 'Body text')
        output.xref_set_key(page.xref, 'CropBox', '[8.50392 8.50392 603.7795 793.70077]')
        return output.tobytes()


class NestedFigureRedactionTests(unittest.TestCase):
    def test_empty_box_and_real_title_keep_original_image_placement_and_color(self):
        source = figure_document()
        with fitz.open(stream=source, filetype='pdf') as original:
            before = original[0]
            placement = before.get_image_info()[0]
            for title in (False, True):
                with self.subTest(delete_panel_title=title), fitz.open(stream=source, filetype='pdf') as edited:
                    page = edited[0]
                    rectangle = page.search_for('Panel title')[0] if title else (10, 700, 12, 703)
                    page.add_redact_annot(rectangle, fill=False, cross_out=False)
                    apply_text_redactions(page)
                    with fitz.open(stream=edited.tobytes(), filetype='pdf') as saved:
                        after = saved[0]
                        self.assertEqual(placement['transform'], after.get_image_info()[0]['transform'])
                        self.assertEqual(bool(after.search_for('Panel title')), not title)
                        self.assertTrue(after.search_for('Axis'))
                        self.assertTrue(after.search_for('Body text'))
                        clip = fitz.Rect(placement['bbox']) if title else before.rect
                        opts = {'matrix': fitz.Matrix(2, 2), 'clip': clip}
                        self.assertEqual(before.get_pixmap(**opts).samples, after.get_pixmap(**opts).samples)

    def test_caption_ink_must_be_only_paint_in_figure_edge(self):
        for other_paint in (False, True):
            with self.subTest(other_paint=other_paint), TemporaryDirectory() as folder:
                source = Path(folder) / 'caption.pdf'
                with fitz.open() as doc:
                    page = doc.new_page()
                    page.insert_text((30, 50), 'Spring')
                    ink = fitz.Rect(page.get_bboxlog()[0][1])
                    edge = ink.y1 - .25
                    chars = [{'text': chr(code), 'origin': origin}
                             for code, _, origin, _ in page.get_texttrace()[0]['chars']]
                    if other_paint:
                        page.draw_line((160, edge + .1), (175, edge + .1), width=.15)
                    doc.save(source)
                title = {'page': 1, 'kind': 'caption', 'rect': [ink.x0, ink.y0, ink.x1, edge - .1],
                         'parts': [{'chars': chars}]}
                region = {'page': 1, 'kind': 'figure', 'rect': [10, edge, 200, 130]}
                result = separate_caption_edges(source, [region], [title])[0]
                self.assertEqual(result['rect'][1], edge if other_paint else ink.y1)
