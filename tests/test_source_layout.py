"""源版面的真实 PDF 回归：跨页绕图、锚点保留、溢出和全量候选原子性。"""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as fitz
from PIL import Image

from paperlocale.source_layout import extract_layout, load_plan, save_json, fit_unit, digest, CITATION, anchor_errors
from paperlocale.preserved_workflow import run_preserved
from paperlocale.providers import TranslationProvider, Translation
from paperlocale.domains import load_domain_pack
from paperlocale.workflow import initialize_run, load_manifest
from paperlocale.image_geometry import visible_image_regions
from paperlocale.safe_text import fixed_text_rectangles
from paperlocale.font_geometry import open_source_for_editing, restore_source_fonts


def make_fixture(root):
    """自有三页样例，正文跨页后被图片再次分开；保留一张表与公式/引用。"""
    path = root / 'source.pdf'
    with fitz.open() as doc:
        p = doc.new_page(width=600, height=800)
        # 自有图形页眉使小型稀疏夹具与真实论文一样具有足够非白内容，
        # 空白页门禁仍按生产阈值运行，不为测试改动或跳过 QA。
        p.draw_rect((40, 20, 560, 45), fill=(.2, .4, .6))
        p.insert_textbox((40, 650, 560, 740),
            'A detailed experiment describes the response of plants across many regions. The result depends on the', fontsize=10)
        p = doc.new_page(width=600, height=800)
        # 自有图形页眉使小型稀疏夹具与真实论文一样具有足够非白内容，
        # 空白页门禁仍按生产阈值运行，不为测试改动或跳过 QA。
        p.draw_rect((40, 20, 560, 45), fill=(.2, .4, .6))
        p.insert_textbox((40, 80, 560, 140),
            'remaining water [1] in deep layers and the distribution of roots. The observations show that', fontsize=10)
        img = BytesIO()
        Image.new('RGB', (30, 30), (40, 120, 160)).save(img, format='PNG')
        p.insert_image((60, 180, 200, 320), stream=img.getvalue())
        p.insert_text((250, 240), 'x = 2', fontsize=12)
        p.insert_textbox((40, 400, 560, 440),
            'different layers work together under water stress and therefore require an integrated assessment of the', fontsize=10)
        p = doc.new_page(width=600, height=800)
        # 自有图形页眉使小型稀疏夹具与真实论文一样具有足够非白内容，
        # 空白页门禁仍按生产阈值运行，不为测试改动或跳过 QA。
        p.draw_rect((40, 20, 560, 45), fill=(.2, .4, .6))
        p.insert_textbox((40, 80, 560, 140),
            'whole profile. These observations demonstrate the value of measuring all layers together.', fontsize=10)
        for y in (200, 225, 250):
            p.draw_line((40, y), (300, y))
        for x in (40, 170, 300):
            p.draw_line((x, 200), (x, 250))
        p.insert_text((50, 217), 'Depth', fontsize=10)
        p.insert_text((180, 217), 'Value', fontsize=10)
        p.insert_text((50, 242), '10', fontsize=10)
        p.insert_text((180, 242), '20', fontsize=10)
        doc.save(path)
    return path


class Provider(TranslationProvider):
    calls = 0
    sources = None
    def translate(self, segments, context):
        self.calls += 1
        self.sources = [s.source for s in segments]
        return [Translation(s.id, '研究表明水分{v0}影响植物生长。') for s in segments]


class SourceLayoutTests(unittest.TestCase):
    def test_math_line_rejoins_source_blocks_in_physical_reading_order(self):
        from paperlocale.source_layout import _join_math_line_fragments

        def part(text, x0, x1, baseline, *, formula=False):
            return {'text': text, 'rect': [x0, baseline-9, x1, baseline+2],
                    'size': 10, 'baseline': baseline, 'fixed': formula,
                    'chars': [{'text': text}], **({'math_island': True, 'strokes': [{'width': .5}]}
                                                if formula else {})}

        def block(label, parts, page=4):
            rect = fitz.Rect(parts[0]['rect'])
            for piece in parts[1:]:
                rect |= fitz.Rect(piece['rect'])
            return {'id': label, 'page': page, 'kind': 'body',
                    'rect': list(rect), 'parts': parts, 'text': label}

        first = part('is 1.3', 40, 78, 100)
        fraction = part('formula', 80, 145, 100, formula=True)
        tail = part('that', 147, 168, 100)
        previous = part('While', 80, 130, 88)
        off_line = block('different baseline', [part('another row', 146, 200, 112)])
        next_page = block('different page', [part('same coordinates', 147, 195, 100)], page=5)
        result = _join_math_line_fragments([block('right', [tail]), off_line,
                    block('center', [previous, fraction]), block('left', [first]), next_page])

        self.assertEqual(result[0]['parts'], [previous, first, fraction, tail])
        self.assertIs(result[0]['parts'][2], fraction)
        self.assertEqual(result[0]['text'], 'While is 1.3 formula that')
        self.assertEqual(result[1:], [off_line, next_page])
        # 两个多行块即使有一行碰到公式，也各保留自身段落身份。
        preceding = block('preceding paragraph', [previous, first])
        following = block('following paragraph', [fraction, part('in another line', 80, 155, 112)])
        self.assertEqual(_join_math_line_fragments([preceding, following]), [preceding, following])

    def test_mixed_italic_prose_translates_to_and_as_but_keeps_variable(self):
        from paperlocale.source_layout import _parts
        spans = []
        x = 40
        for value, italic in [('Note: ', False), ('belonging to land, denoted as x', True)]:
            chars = [{'c': c, 'origin': [x+i*5, 100], 'bbox': [x+i*5, 90, x+(i+1)*5, 103]}
                     for i, c in enumerate(value)]
            spans.append({'font': 'Times-Italic' if italic else 'Times-Roman', 'flags': 2 if italic else 0,
                          'size': 10, 'origin': [x, 100], 'chars': chars})
            x += len(value)*5
        parts = _parts({'lines': [{'spans': spans}]}, 1, [], paragraph=True,
                       italic_words=True, short_prose=True)
        prose = ''.join(p['text'] for p in parts if not p['fixed'])
        fixed = ''.join(p['text'] for p in parts if p['fixed'])
        self.assertIn('belonging to land, denoted as', prose)
        self.assertEqual(fixed.strip(), 'x')

    def test_italic_prose_counts_letters_in_a_separate_cff_ligature(self):
        from paperlocale.source_layout import _parts
        spans, x = [], 40
        # 同一行、同一基线，连字回退子集没有独立的斜体 flag。
        for value, font in [('How to de', 'AdvOTabcd.I'), ('ﬁ', 'AdvOTabcd.I+fb'),
                            ('ne a seedling?', 'AdvOTabcd.I')]:
            chars = [{'c': c, 'origin': [x+i*5, 100], 'bbox': [x+i*5, 90, x+(i+1)*5, 103]}
                     for i, c in enumerate(value)]
            spans.append({'font': font, 'flags': 0, 'size': 10, 'origin': [x, 100], 'chars': chars})
            x += len(value)*5
        block = {'lines': [{'spans': spans}]}
        old = _parts(block, 1, [], paragraph=True, italic_words=True, short_prose=True)
        new = _parts(block, 1, [], paragraph=True, italic_words=True, short_prose=True, ligature_prose=True)
        self.assertTrue(any(p['fixed'] for p in old))
        self.assertFalse(any(p['fixed'] for p in new))
        self.assertEqual(''.join(p['text'] for p in new), 'How to deﬁne a seedling?')

    def test_vector_fraction_stays_whole_and_ordinary_underline_does_not(self):
        """分子分母与原横线共同保护；单行数学下划线不能被当作分式。"""
        from copy import deepcopy
        from paperlocale.source_layout import _preserve_vector_fractions
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'fraction.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                page.draw_line((100, 100), (125, 100), width=.4)
                doc.save(source)
            def part(text, baseline, fixed=True):
                return {'text': text, 'page': 1, 'fixed': fixed, 'size': 8,
                        'baseline': baseline, 'rect': [100, baseline-6, 124, baseline+2],
                        'chars': [{'text': text, 'origin': [100, baseline],
                                   'rect': [100, baseline-6, 124, baseline+2]}]}
            original = [{'id': 'body', 'page': 1, 'kind': 'body', 'rect': [40, 80, 200, 120],
                         'text': 'Ratio P Q follows.', 'parts': [part('Ratio', 90, False),
                            part('P', 97), part('Q', 106), part('follows.', 112, False)]}]
            blocks = deepcopy(original)
            _preserve_vector_fractions(source, blocks)
            self.assertEqual([p['text'] for p in blocks[0]['parts']], ['Ratio', 'follows.'])
            self.assertEqual(blocks[1]['kind'], 'formula')
            self.assertEqual(blocks[1]['parts'], original[0]['parts'][1:3])
            ordinary = deepcopy(original)
            ordinary[0]['parts'][2] = part('Q', 97)
            before = deepcopy(ordinary)
            _preserve_vector_fractions(source, ordinary)
            self.assertEqual(ordinary, before)

    def test_detached_formula_opener_uses_run_rectangles(self):
        from paperlocale.source_layout import _detach_formula_openers
        prose = {'page': 1, 'text': 'The explanation.', 'fixed': False,
                 'rect': [10, 10, 100, 20], 'size': 10}
        opener = {'page': 1, 'text': '(', 'fixed': True,
                  'rect': [10, 22, 14, 34], 'size': 10}
        body = {'id': 'body', 'page': 1, 'kind': 'body', 'parts': [prose, opener],
                'rect': [10, 10, 100, 34], 'text': 'The explanation. ('}
        formula = {'id': 'formula', 'page': 1, 'kind': 'formula', 'rect': [15, 22, 100, 34]}
        blocks = [body, formula]
        _detach_formula_openers(blocks)
        self.assertEqual(body['rect'], prose['rect'])
        self.assertEqual(body['parts'], [prose])
        self.assertEqual(blocks[-1]['parts'], [opener])
        self.assertEqual(blocks[-1]['kind'], 'formula')

    def test_fragmented_author_names_keep_word_boundaries(self):
        from paperlocale.source_layout import _preserve_front_matter
        blocks = [
            {'kind': 'body', 'page': 1, 'rect': [0, 0, 200, 20], 'text': 'Research title',
             'parts': [{'text': 'Research title', 'size': 18}]},
            {'kind': 'body', 'page': 1, 'rect': [0, 30, 200, 45], 'text': 'Qimin Deng1 · Sheng Wu2',
             'parts': [{'text': text, 'size': size} for text, size in
                       [('Qimin', 10), ('Deng', 10), ('1', 7), ('· Sheng', 10), ('Wu', 10), ('2', 7)]]},
            {'kind': 'body', 'page': 1, 'rect': [0, 60, 200, 70], 'text': 'Abstract',
             'parts': [{'text': 'Abstract', 'size': 10}]}]
        _preserve_front_matter(blocks, paragraph=True, middle_dot_names=True, spaced_names=True)
        self.assertEqual(blocks[1]['kind'], 'preserve')
        self.assertEqual(blocks[2]['kind'], 'body')

    def test_author_separators_and_asce_credentials_are_metadata_only(self):
        from paperlocale.source_layout import _preserve_front_matter
        def block(text,y,size):
            return {'kind':'body','page':1,'rect':[0,y,400,y+size],'text':text,
                    'parts':[{'size':size,'text':text}]}
        for text,asce in [('Qimin Deng · Louise J. Slater · Christian L. E. Franzke',False),
                          ('Sushree Swagatika Swain, Aff.M.ASCE; Ashok Mishra; and Chandranath Chatterjee',True),
                          ('Dineshkumar Muthuvel and Amai Mahesha, M.ASCE',True)]:
            blocks=[block('Research title',10,18),block(text,50,12),block('Abstract',90,10),block('Normal text here.',110,10)]
            _preserve_front_matter(blocks,paragraph=True,middle_dot_names=True,asce_credentials=asce)
            self.assertEqual(blocks[1]['kind'],'preserve',text)
            self.assertEqual(blocks[3]['kind'],'body')

    def test_author_surname_particles_require_a_raised_affiliation_marker(self):
        from paperlocale.source_layout import _preserve_front_matter

        def block(text, y, size, parts=None):
            return {'kind': 'body', 'page': 1, 'rect': [0, y, 400, y + size], 'text': text,
                    'parts': parts or [{'size': size, 'text': text, 'baseline': y + size}]}

        for enabled, marker_size, marker_baseline, expected in (
            (True, 8.5, 56.7, 'preserve'), (False, 8.5, 56.7, 'body'),
            (True, 12, 56.7, 'body'), (True, 8.5, 62, 'body'), (True, None, None, 'body'),
        ):
            parts = [{'size': 12, 'text': 'Tobias van Elst', 'baseline': 62, 'fixed': False}]
            if marker_size is not None:
                parts.append({'size': marker_size, 'text': '38', 'baseline': marker_baseline, 'fixed': True})
            blocks = [block('Research title', 10, 18), block('Tobias van Elst38', 50, 12, parts),
                      block('Abstract', 90, 10)]
            _preserve_front_matter(blocks, paragraph=True, spaced_names=True, surname_particles=enabled)
            self.assertEqual(blocks[1]['kind'], expected)
            self.assertEqual(blocks[2]['kind'], 'body')

    def test_royal_society_continued_author_metadata(self):
        from types import SimpleNamespace
        from paperlocale.source_layout import _royal_society_author_continuation

        def span(text, size, baseline):
            return {'chars': [{'c': c} for c in text], 'size': size, 'origin': (42, baseline)}

        page = SimpleNamespace(number=1, rect=fitz.Rect(0, 0, 600, 800))
        block = {'bbox': (42, 40, 285, 110), 'lines': [
            {'spans': [span('18', 6.4, 45), span('Department of Geography', 9, 49)]},
            {'spans': [span('19', 6.4, 66), span('Department of Biology', 9, 70)]},
        ]}
        value = '18Department of Geography 19Department of Biology'
        self.assertIn('作者单位', _royal_society_author_continuation(page, block, value))
        block['lines'][0]['spans'][0]['origin'] = (42, 49)
        self.assertIsNone(_royal_society_author_continuation(page, block, value))
        ids = 'AKl, 0000-0000-0000-0001; LŠ, 0000-0000-0000-0002; TSE-M, 0000-0000-0000-000X;'
        self.assertIn('ORCID', _royal_society_author_continuation(page, block, ids))
        self.assertIsNone(_royal_society_author_continuation(page, block, 'Additional details: ' + ids))
        page.number = 2
        self.assertIsNone(_royal_society_author_continuation(page, block, ids))

    def test_royal_society_reads_data_statement_above_cross_column_references(self):
        from paperlocale.source_layout import _preserve_auxiliary_sections

        def block(kind, text, page, y):
            return {'kind': kind, 'text': text, 'page': page, 'rect': (310, y, 550, y + 20), 'parts': []}

        for enabled, expected in ((True, 'body'), (False, 'preserve')):
            blocks = [block('reference', 'References', 7, 560),
                      block('body', 'Data accessibility. The archive is public.', 7, 42),
                      block('body', 'Data accessibility. Other text.', 7, 590),
                      block('body', 'Continued bibliography.', 8, 32)]
            _preserve_auxiliary_sections(blocks, paragraph=True, visual_boundaries=True,
                                         royal_society=enabled)
            self.assertEqual([item['kind'] for item in blocks], ['reference', expected, 'preserve', 'preserve'])

    def test_wiley_contact_sidebar_does_not_mark_overlapping_abstract_as_preserved(self):
        from paperlocale.source_layout import _preserve_auxiliary_sections, _wiley_front_matter

        def block(text, x0, y0, x1, height=10):
            return {'kind': 'body', 'text': text, 'page': 1, 'page_width': 595,
                    'rect': (x0, y0, x1, y0 + height), 'parts': []}

        for with_funding in (True, False):
            abstract = block('Abstract', 203.2, 240, 244)
            contact = block('Correspondence', 45, 480, 100)
            email = block('Corresponding author email', 45, 492, 176)
            prose = [block('Friction velocity and carbon dioxide flux were compared.', 203.1, 496, 540),
                     block('The result was observed at 34% of analyzed sites.', 203.2, 512, 540)]
            affiliations = [block(f'{n}Department of Earth Science', 45, y, 175, height=20)
                            for n, y in enumerate((234, 272, 310), 1)]
            for affiliation in affiliations:
                affiliation['parts'] = [{'fixed': True, 'text': affiliation['text'].split(' ')[0]}]
            blocks = [abstract, contact, email, *prose, *affiliations]
            if with_funding:
                blocks.append(block('Funding information', 45, 540, 111))
            gutter = _wiley_front_matter(blocks)
            if with_funding:
                self.assertAlmostEqual(gutter, 202.2)
            else:
                self.assertIsNone(gutter)
            blocks.sort(key=lambda b: (b['rect'][0] >= (gutter or 297.5), b['rect'][1]))
            _preserve_auxiliary_sections(blocks, paragraph=True, visual_boundaries=True)
            self.assertEqual(email['kind'], 'preserve')
            self.assertEqual([p['kind'] for p in prose], ['body' if with_funding else 'preserve'] * 2)
            self.assertEqual([b['kind'] for b in affiliations], ['preserve' if with_funding else 'body'] * 3)

    def test_default_colour_space_survives_text_redaction(self):
        from paperlocale.safe_text import restore_default_color_spaces
        with fitz.open() as source:
            page = source.new_page(width=200, height=200)
            page.draw_rect((20, 20, 60, 60), color=None, fill=(.2, .5, .7))
            page.insert_text((20, 100), 'Remove this text')
            resources = int(source.xref_get_key(page.xref, 'Resources')[1].split()[0])
            source.xref_set_key(resources, 'ColorSpace',
                '<</DefaultRGB [/CalRGB <</WhitePoint [0.9505 1 1.089] /Gamma [2 2 2]>>]>>')
            data = source.tobytes()
        with fitz.open(stream=data, filetype='pdf') as source, fitz.open(stream=data, filetype='pdf') as target:
            target[0].add_redact_annot((15, 80, 160, 110), fill=False)
            target[0].apply_redactions(images=0, graphics=0, text=0)
            self.assertEqual(target.xref_get_key(target[0].xref, 'Resources/ColorSpace/DefaultRGB')[0], 'null')
            self.assertTrue(restore_default_color_spaces(target[0], source[0]))
            with fitz.open(stream=target.tobytes(), filetype='pdf') as reopened:
                clip = fitz.Rect(15, 15, 65, 65)
                self.assertEqual(source[0].get_pixmap(clip=clip).samples,
                                 reopened[0].get_pixmap(clip=clip).samples)
                self.assertNotIn('Remove', reopened[0].get_text())

    def test_default_colour_spaces_stay_with_renamed_forms(self):
        from paperlocale.safe_text import restore_default_color_spaces

        with fitz.open() as source:
            page = source.new_page(width=200, height=200)
            page.insert_text((20, 110), 'Remove this text')
            resources = int(source.xref_get_key(page.xref, 'Resources')[1].split()[0])
            stream = source.get_new_xref()
            source.update_object(stream, '<<>>')
            # 两个同外框 Form 的校准不同。删除远处正文后只能通过实际 Do
            # 变换找回各自定义，并验证图片范围内的整块像素。
            calls = []
            for index, x in enumerate((20, 75), 1):
                form = source.get_new_xref()
                source.update_object(form, f'<</Type /XObject /Subtype /Form /FormType 1 '
                    f'/BBox [0 0 30 30] /Resources <</ColorSpace <</DefaultRGB '
                    f'[/CalRGB <</WhitePoint [0.9505 1 1.089] /Gamma [{index + 1} 2 2]>>]>>>>>>')
                source.update_stream(form, b'.2 .5 .7 rg 0 0 30 30 re f')
                name = f'OriginalMark{index}'
                source.xref_set_key(resources, f'XObject/{name}', f'{form} 0 R')
                calls.append(f'q 1 0 0 1 {x} 140 cm /{name} Do Q')
            source.update_stream(stream, '\n'.join(calls).encode())
            source.xref_set_key(page.xref, 'Contents',
                                '[' + ' '.join(f'{xref} 0 R' for xref in page.get_contents() + [stream]) + ']')
            data = source.tobytes()
        with fitz.open(stream=data, filetype='pdf') as source, fitz.open(stream=data, filetype='pdf') as target:
            target[0].add_redact_annot((15, 90, 150, 120), fill=False)
            target[0].apply_redactions(images=0, graphics=0, text=0)
            forms = target[0].get_xobjects()
            self.assertNotEqual({name for _, name, *_ in source[0].get_xobjects()},
                                {name for _, name, *_ in forms})
            self.assertTrue(all(target.xref_get_key(ref, 'Resources/ColorSpace/DefaultRGB')[0] == 'null'
                                for ref, *_ in forms))
            self.assertTrue(restore_default_color_spaces(target[0], source[0]))
            repaired = target.tobytes()
        # 与实际工作流一致，先结束编辑，再从落盘内容比较色彩空间和像素。
        with fitz.open(stream=data, filetype='pdf') as source, fitz.open(stream=repaired, filetype='pdf') as reopened:
            clip = fitz.Rect(15, 25, 110, 65)
            self.assertEqual(reopened[0].get_pixmap(clip=clip).samples, source[0].get_pixmap(clip=clip).samples)
            self.assertEqual(reopened.xref_get_key(reopened[0].xref, 'Resources/ColorSpace/DefaultRGB')[0], 'null')
            self.assertNotIn('Remove', reopened[0].get_text())

    def test_overlapping_footer_boxes_restore_native_text_on_transparent_page(self):
        from paperlocale.safe_text import restore_changed_isolated_regions

        with fitz.open() as source, fitz.open() as target:
            source_page = source.new_page(width=200, height=200)
            target_page = target.new_page(width=200, height=200)
            source_page.insert_text((30, 180), 'Original footer', fontname='tiro')
            source_page.insert_text((30, 140), 'Original body', fontname='tiro')
            target_page.insert_text((30.5, 180), 'Original footer', fontname='tiro')
            target_page.insert_text((30, 140), 'Translated body', fontname='tiro')
            clip = fitz.Rect(20, 163, 115, 191)
            matrix = fitz.Matrix(2, 2)
            # 同一个页脚的版面框和字符框交叠。重放应保留原生墨迹和透明底，
            # 字形只能出现一次，邻近可写正文仍留在候选。
            self.assertTrue(restore_changed_isolated_regions(target_page, source_page,
                [{'rect': [25, 125, 110, 148]}],
                [{'rect': [28, 170, 112, 184]}, {'rect': [27, 167, 109, 187]}]))
            with fitz.open(stream=target.tobytes(), filetype='pdf') as output:
                self.assertEqual(output[0].get_text().count('Original footer'), 1)
                self.assertIn('Translated body', output[0].get_text())
                painted = [''.join(chr(char[0]) for char in span['chars']) for span in output[0].get_texttrace()]
                self.assertEqual(sum('Original footer' in span for span in painted), 1)
                self.assertFalse(any('Original body' in span for span in painted))
                self.assertEqual(source_page.get_pixmap(matrix=matrix, clip=clip, alpha=True).samples,
                                 output[0].get_pixmap(matrix=matrix, clip=clip, alpha=True).samples)

    def test_crop_can_drop_entire_disjoint_form_without_reencoding_fixed_text(self):
        from paperlocale.safe_text import _clip_native_source

        with fitz.open() as original, fitz.open() as nested, fitz.open() as excerpt:
            nested_page = nested.new_page(width=100, height=100)
            nested_page.insert_text((10, 50), 'Outside form')
            source = original.new_page(width=300, height=200)
            source.show_pdf_page(fitz.Rect(0, 0, 100, 100), nested, 0)
            source.insert_text((20, 115), 'Outside body')
            source.insert_text((150, 100), 'Fixed bibliography')
            area = fitz.Rect(145, 65, 280, 120)
            # 模拟原生裁剪结果无法通过保版门禁，走保留内容流原字节的路径。
            with patch.object(fitz.Page, 'clip_to_rect', lambda page, rect: None, create=True):
                _clip_native_source(excerpt, source, area)
            glyph_text = [''.join(chr(glyph[0]) for glyph in span['chars'])
                          for span in excerpt[0].get_texttrace()]
            self.assertEqual(glyph_text, ['Fixed bibliography'])
            self.assertEqual(excerpt[0].get_pixmap(clip=area, dpi=288).samples,
                             source.get_pixmap(clip=area, dpi=288).samples)
            self.assertFalse(excerpt.get_ocgs())

    def test_neighbouring_block_empty_corner_does_not_cover_body(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'staggered.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'An independent phrase.', fontsize=10)
                page.insert_text((210, 100), 'The following paragraph', fontsize=10, fontname='hebo')
                page.insert_text((40, 116), 'returns to the left edge and continues here.',
                                 fontsize=10, fontname='hebo')
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            first = next(p for u in units for slot in u['slots'] for p in slot
                         if p['text'] == 'An independent phrase.')
            self.assertFalse(first['protected_rects'])
            self.assertGreater(len(plan['blocks']), 1)

    def test_justified_words_share_one_continuous_writing_line(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'justified.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'Individual', fontsize=10)
                page.insert_text((96, 100), 'extremes', fontsize=10)
                page.insert_text((147, 100), 'remain.', fontsize=10)
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual(len(units), 1)
            self.assertEqual(len(units[0]['slots'][0]), 1)
            part = units[0]['slots'][0][0]
            self.assertIn('Individual extremes remain.', units[0]['source'])
            self.assertLessEqual(part['rect'][0], 40)
            self.assertGreater(part['rect'][2], 147)

    def test_line_leading_can_be_used_without_crossing_neighbouring_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'leading.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'The first line continues into\nthe second line of this paragraph.',
                                 fontsize=10, lineheight=1.4)
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            parts = [p for u in units for slot in u['slots'] for p in slot]
            self.assertEqual(len(parts), 2)
            first, second = parts
            self.assertGreater(first['writing_rect'][3], first['rect'][3])
            self.assertLess(second['writing_rect'][1], second['rect'][1])
            self.assertLessEqual(first['writing_rect'][3], second['writing_rect'][1])
            self.assertEqual(first['writing_rect'][1], first['rect'][1])
            self.assertEqual(second['writing_rect'][3], second['rect'][3])

    def test_publisher_italic_variables_keep_adjacent_operators_and_functions(self):
        from paperlocale.source_layout import _parts
        spans, x = [], 40
        for text, font in [('where ', 'Body'), ('R', 'Publisher.I'),
                           (' = exp α0', 'Body'), (' changes.', 'Body')]:
            chars = []
            for char in text:
                chars.append({'c': char, 'origin': (x, 100), 'bbox': (x, 92, x + 5, 102)})
                x += 5
            spans.append({'chars': chars, 'font': font, 'size': 10, 'flags': 0})
        parts = _parts({'lines': [{'spans': spans}]}, 1, [])
        fixed = ''.join(p['text'] for p in parts if p['fixed'])
        ordinary = ''.join(p['text'] for p in parts if not p['fixed'])
        for token in ['R', '=', 'exp', 'α0']:
            self.assertIn(token, fixed)
        self.assertIn('where', ordinary)
        self.assertIn('changes.', ordinary)

    def test_punctuation_between_fixed_variables_is_not_translatable_prose(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'formula.pdf'
            with fitz.open() as doc:
                page=doc.new_page()
                page.insert_text((40,100),'xx',fontname='tiit',fontsize=10)
                page.insert_text((51,100),'; ',fontname='tiro',fontsize=10)
                page.insert_text((57,100),'yy',fontname='tiit',fontsize=10)
                doc.save(source)
            modern=extract_layout(source,paragraph=True)
            legacy=extract_layout(source,paragraph=True,symbol_revision=0)
            self.assertEqual(modern['symbol_revision'],11)
            self.assertEqual(modern['blocks'][0]['kind'],'formula')
            self.assertEqual(legacy['blocks'][0]['kind'],'body')
            path=Path(tmp)/'plan.json';save_json(path,legacy)
            self.assertEqual(load_plan(source,path,paragraph=True)[0],legacy)

    def test_variant_greek_symbols_keep_original_glyphs_with_versioned_plan(self):
        from paperlocale.source_layout import _parts
        text='The function ϕ and parameter ϑ describe changes.'
        span={'font':'Body','size':10,'flags':0,
              'chars':[{'c':c,'origin':(40+i*5,100),'bbox':(40+i*5,92,45+i*5,102)} for i,c in enumerate(text)]}
        block={'lines':[{'spans':[span]}]}
        parts=_parts(block,1,[],paragraph=True)
        self.assertEqual(''.join(p['text'] for p in parts if p['fixed']), 'ϕϑ')
        legacy=_parts(block,1,[],paragraph=True,greek_variants=False)
        self.assertNotIn('ϕ', ''.join(p['text'] for p in legacy if p['fixed']))

    def test_math_font_brackets_and_control_codes_remain_source_glyphs(self):
        from paperlocale.source_layout import _parts
        spans = []
        for index, (text, font) in enumerate([('ðÞ', 'PublisherMthSyN'), ('\x02\x03', 'CustomSymbols'),
                                               ('ð', 'OrdinaryBody')]):
            spans.append({'font': font, 'size': 10, 'flags': 0,
                          'chars': [{'c': c, 'origin': (40 + index * 20 + i * 5, 100),
                                     'bbox': (40 + index * 20 + i * 5, 92, 45 + index * 20 + i * 5, 102)}
                                    for i, c in enumerate(text)]})
        parts = _parts({'lines': [{'spans': spans}]}, 1, [])
        self.assertEqual(''.join(p['text'] for p in parts if p['fixed']), 'ðÞ\x02\x03')
        self.assertEqual(''.join(p['text'] for p in parts if not p['fixed']), 'ð')

    def test_italic_word_broken_at_line_end_is_not_a_variable(self):
        from paperlocale.source_layout import _parts
        text = 'Sce-'
        span = {'font': 'Publisher.I', 'size': 10, 'flags': 0,
                'chars': [{'c': c, 'origin': (40 + i * 5, 100),
                           'bbox': (40 + i * 5, 92, 45 + i * 5, 102)} for i, c in enumerate(text)]}
        parts = _parts({'lines': [{'spans': [span]}]}, 1, [])
        self.assertEqual(''.join(p['text'] for p in parts if not p['fixed']), 'Sce-')

    def test_statistical_relation_keeps_small_subscript_digits_with_variable(self):
        from paperlocale.source_layout import _parts
        spans, x = [], 40
        for text, font, size in [('F', 'Publisher.I', 10), ('1,180544', 'Body', 6),
                                 (' = 11887', 'Body', 10), (' indicates evidence.', 'Body', 10)]:
            chars = []
            for char in text:
                chars.append({'c': char, 'origin': (x, 100), 'bbox': (x, 92, x + 5, 102)})
                x += 5
            spans.append({'chars': chars, 'font': font, 'size': size, 'flags': 0})
        parts = _parts({'lines': [{'spans': spans}]}, 1, [])
        self.assertEqual(''.join(p['text'] for p in parts if p['fixed']), 'F1,180544 = 11887')
        self.assertIn('indicates evidence.', ''.join(p['text'] for p in parts if not p['fixed']))

    def test_math_bar_encoded_as_letter_does_not_hide_italic_variable(self):
        from paperlocale.source_layout import _parts
        spans, x = [], 40
        for text, font, size in [('j', 'MathSymbol', 10), ('Y e', 'Publisher.I', 10),
                                 (' + 1', 'Body', 6), (' and productivity', 'Body', 10)]:
            chars = []
            for char in text:
                chars.append({'c': char, 'origin': (x, 100), 'bbox': (x, 92, x + 5, 102)})
                x += 5
            spans.append({'chars': chars, 'font': font, 'size': size, 'flags': 0})
        parts = _parts({'lines': [{'spans': spans}]}, 1, [])
        self.assertEqual(''.join(p['text'] for p in parts if p['fixed']).replace(' ', ''), 'jYe+1')
        self.assertIn('and productivity', ''.join(p['text'] for p in parts if not p['fixed']))

    def test_standard_deviation_function_is_fixed_only_beside_math(self):
        from paperlocale.source_layout import _parts
        spans, x = [], 40
        for text, font in [('SD of samples; ', 'Body'), ('x', 'Publisher.I'),
                           ('=SD(', 'Body'), ('x', 'Publisher.I'), (') and ', 'Body'),
                           ('SD', 'Body'), ('ð', 'MathSymbol'), ('x', 'Publisher.I'), ('Þ', 'MathSymbol')]:
            chars = []
            for char in text:
                chars.append({'c': char, 'origin': (x, 100), 'bbox': (x, 92, x + 5, 102)})
                x += 5
            spans.append({'chars': chars, 'font': font, 'size': 10, 'flags': 0})
        parts = _parts({'lines': [{'spans': spans}]}, 1, [])
        self.assertEqual(''.join(p['text'] for p in parts if p['fixed']), 'x=SD(x)SDðxÞ')
        self.assertEqual(''.join(p['text'] for p in parts if not p['fixed']), 'SD of samples;  and ')

    def test_body_ink_overhang_is_editable_but_neighboring_ink_is_not(self):
        """排印软连字符不阻断原字形掩模，邻近图形的像素仍须保留。"""
        import re
        from fontTools.fontBuilder import FontBuilder
        from fontTools.pens.t2CharStringPen import T2CharStringPen
        from paperlocale.source_layout import verify_unchanged
        builder = FontBuilder(1000, isTTF=False)
        builder.setupGlyphOrder(['.notdef','space','j'])
        builder.setupCharacterMap({32:'space',106:'j'})
        strings = {}
        advances = {'.notdef': 500, 'space': 250, 'j': 500}
        for name, advance in advances.items():
            pen = T2CharStringPen(advance,None)
            if name == 'j':
                pen.moveTo((-200,-100)); pen.lineTo((300,-100))
                pen.lineTo((300,700)); pen.lineTo((-200,700)); pen.closePath()
            strings[name] = pen.getCharString()
        builder.setupCFF('Overhang',{'FullName':'Overhang','FamilyName':'Overhang','Weight':'Regular'},strings,{})
        builder.setupHorizontalMetrics({name:(advance,0) for name,advance in advances.items()})
        builder.setupHorizontalHeader(ascent=800,descent=-200)
        builder.setupNameTable({'familyName':'Overhang','styleName':'Regular'})
        builder.setupOS2(sTypoAscender=800,sTypoDescender=-200,usWinAscent=800,usWinDescent=200)
        builder.setupPost()
        data = BytesIO(); builder.font['CFF '].cff.compile(data,builder.font)
        with tempfile.TemporaryDirectory() as tmp:
            source,target = Path(tmp)/'source.pdf',Path(tmp)/'target.pdf'
            with fitz.open() as doc:
                p = doc.new_page(width=200,height=200)
                font = p.insert_font(fontname='Overhang',fontbuffer=data.getvalue())
                p.insert_text((100,100),'j',fontname='Overhang',fontsize=10)
                descendant = int(re.search(r'\d+',doc.xref_get_key(font,'DescendantFonts')[1]).group())
                descriptor = int(doc.xref_get_key(descendant,'FontDescriptor')[1].split()[0])
                stream = int(doc.xref_get_key(descriptor,'FontFile3')[1].split()[0])
                doc.xref_set_key(stream,'Subtype','/Type1C')
                widths = ' '.join(map(str, [250] + [500] * 74))
                doc.update_object(font,f'<< /Type /Font /Subtype /Type1 /BaseFont /Overhang /FirstChar 32 /LastChar 106 /Widths [{widths}] /Encoding /WinAnsiEncoding /FontDescriptor {descriptor} 0 R >>')
                text_stream = p.get_contents()[0]
                program = b'BT /Overhang 10 Tf 1 0 0 1 100 100 Tm <6a> Tj ET\n'
                # Wiley 将不同字宽的断词空格写在同一原点，再用 ActualText 标为软连字符。
                program += b'/Span << /ActualText <FEFF00AD> >> BDC\n'
                program += b'BT /Overhang 10 Tf 1 0 0 1 100 100 Tm <20> Tj ET\nEMC'
                doc.update_stream(text_stream,program)
                p.draw_rect((90,95,92,100),fill=(0,0,0))
                doc.save(source)
            with fitz.open(source) as doc:
                chars = [{'text': c['c'], 'origin': c['origin'], 'rect': c['bbox']}
                         for block in doc[0].get_text('rawdict')['blocks']
                         for line in block.get('lines', []) for span in line['spans'] for c in span['chars']]
                self.assertEqual([c['text'] for c in chars], ['j', '\u00ad'])
                self.assertEqual(chars[0]['origin'], chars[1]['origin'])
                self.assertNotEqual(chars[0]['rect'][2], chars[1]['rect'][2])
                edits = [{'page':1,'rect':[100,90,105,103],'chars':chars}]
                doc[0].add_redact_annot((100,90,105,103),fill=False)
                doc[0].apply_redactions(images=0,graphics=0)
                doc.save(target)
            self.assertTrue(verify_unchanged(source,target,edits)['pages'][0]['outside_pixels_equal'])
            with fitz.open(target) as doc:
                doc[0].draw_rect((90,95,92,100),color=None,fill=(1,1,1))
                changed = doc.tobytes()
            target.write_bytes(changed)
            with self.assertRaisesRegex(ValueError,'正文区域外像素改变'):
                verify_unchanged(source,target,edits)

    def test_oversized_cff_metrics_do_not_erase_math_on_previous_line(self):
        """自造合法 CFF：源外框过高，但字形不与下一行相交；最终字体须恢复。"""
        from fontTools.fontBuilder import FontBuilder
        from fontTools.pens.t2CharStringPen import T2CharStringPen
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            builder = FontBuilder(1000, isTTF=False)
            builder.setupGlyphOrder(['.notdef', 'P'])
            builder.setupCharacterMap({80: 'P'})
            charstrings = {}
            for name in ['.notdef', 'P']:
                pen = T2CharStringPen(500, None)
                if name == 'P':
                    pen.moveTo((50, -1000)); pen.lineTo((450, -1000))
                    pen.lineTo((450, 0)); pen.lineTo((50, 0)); pen.closePath()
                charstrings[name] = pen.getCharString()
            builder.setupCFF('FixtureMath', {'FullName': 'FixtureMath', 'FamilyName': 'FixtureMath',
                                           'Weight': 'Regular'}, charstrings, {})
            builder.setupHorizontalMetrics({name: (500, 0) for name in charstrings})
            builder.setupHorizontalHeader(ascent=770, descent=-2958)
            builder.setupNameTable({'familyName': 'FixtureMath', 'styleName': 'Regular'})
            builder.setupOS2(sTypoAscender=770, sTypoDescender=-2958, usWinAscent=770, usWinDescent=2958)
            builder.setupPost()
            builder.font['CFF '].cff[0].FontBBox = [-20, -2958, 1447, 770]
            builder.font.recalcBBoxes = False
            source = root / 'source.pdf'
            # 使用原始 CFF 流嵌入 Type1，与出版社数学字体一致。
            cff_buffer = BytesIO()
            builder.font['CFF '].cff.compile(cff_buffer, builder.font)
            with fitz.open() as document:
                page = document.new_page()
                font_xref = page.insert_font(fontname='FixtureMath', fontbuffer=cff_buffer.getvalue())
                page.insert_text((100, 100), 'P', fontname='FixtureMath', fontsize=8)
                page.insert_text((100, 118), 'abc', fontsize=8)
                # PyMuPDF 默认包装成 CID；改成该夹具明确的单字节 Type1
                # 编码，模拟源论文的 CFF/Type1 配置，无需复制第三方字体。
                import re
                descendant = int(re.search(r'\d+', document.xref_get_key(font_xref, 'DescendantFonts')[1]).group())
                descriptor = int(document.xref_get_key(descendant, 'FontDescriptor')[1].split()[0])
                stream = int(document.xref_get_key(descriptor, 'FontFile3')[1].split()[0])
                document.xref_set_key(stream, 'Subtype', '/Type1C')
                document.xref_set_key(descriptor, 'Ascent', '770')
                document.xref_set_key(descriptor, 'Descent', '-2958')
                document.xref_set_key(descriptor, 'FontBBox', '[-20 -2958 1447 770]')
                document.update_object(font_xref, f'<< /Type /Font /Subtype /Type1 /BaseFont /FixtureMath '
                    f'/FirstChar 80 /LastChar 80 /Widths [500] /Encoding /WinAnsiEncoding '
                    f'/FontDescriptor {descriptor} 0 R >>')
                first_stream = page.get_contents()[0]
                document.update_stream(first_stream, document.xref_stream(first_stream).replace(b'<0001>', b'<50>'))
                document.save(source)
            document, originals = open_source_for_editing(source)
            with document:
                self.assertTrue(originals)
                document[0].add_redact_annot((100, 114, 105, 116), fill=False)
                document[0].apply_redactions(images=0, graphics=0, text=0)
                restore_source_fonts(document, originals)
                for xref, stream in originals.items():
                    if isinstance(stream, str):
                        self.assertEqual(document.xref_object(xref), stream)
                    else:
                        self.assertEqual(document.xref_stream(xref), stream)
                result = document.tobytes()
            with fitz.open(stream=result, filetype='pdf') as written:
                self.assertIn('P', written[0].get_text())
                self.assertNotIn('a', written[0].get_text())
                from paperlocale.font_geometry import source_anchor_ink_rectangles
                with fitz.open(source) as original:
                    clips = source_anchor_ink_rectangles(original[0],
                            [{'text': 'P', 'origin': [100, 100]}], {})
                    self.assertIsNotNone(clips)
                    for value, expected in zip(clips[0], [100.4, 100, 103.6, 108]):
                        self.assertAlmostEqual(value, expected, places=4)
                    def pixels(page):
                        return page.get_pixmap(clip=clips[0], matrix=fitz.Matrix(4, 4)).samples
                    self.assertEqual(pixels(original[0]), pixels(written[0]))
                    from paperlocale.safe_text import verify_fixed_ink
                    protected = [{'page': 1, 'fixed': True, 'rect': list(clips[0]),
                                  'chars': [{'text': 'P', 'origin': [100, 100]}]}]
                    candidate = root / 'candidate.pdf'
                    candidate.write_bytes(written.tobytes())
                    supported, evidence = verify_fixed_ink(source, candidate, result, protected, [])
                    self.assertEqual(supported, {0})
                    self.assertGreater(evidence[0]['fixed_ink_pixels'], 0)
                    written[0].draw_rect(clips[0], color=None, fill=(1, 1, 1))
                    self.assertNotEqual(pixels(original[0]), pixels(written[0]))
                    candidate.write_bytes(written.tobytes())
                    with self.assertRaisesRegex(ValueError, '固定字形墨迹像素改变'):
                        verify_fixed_ink(source, candidate, result, protected, [])

    def test_nonprinting_margin_text_is_preserved_and_body_still_translates(self):
        """真实绘制状态回归，不以颜色、旋转或字符串名单替代可见性证据。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'margin.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_text((60, 100), 'Visible body must still be translated.', fontsize=10)
                page.insert_text((15, 340), '1234567890():,;', rotate=90, color=(1, 1, 1), fontsize=5)
                page.insert_text((30, 340), 'Hidden margin words', rotate=90, color=(1, 1, 1), fontsize=5)
                page.insert_text((45, 340), 'Nonpainting words', rotate=90, render_mode=3, fontsize=5)
                page.insert_text((60, 340), 'Transparent words', rotate=90, fill_opacity=0, fontsize=5)
                page.insert_text((75, 340), '9876543210', rotate=90, fontsize=5)
                doc.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual([u['source'] for u in units], ['Visible body must still be translated.'])
            by_text = {b['text']: b for b in plan['blocks']}
            self.assertEqual(by_text['1234567890():,;']['preserve_reason'], 'white-text-on-blank-background')
            self.assertEqual(by_text['Hidden margin words']['kind'], 'preserve')
            for text in ['Nonpainting words', 'Transparent words']:
                self.assertEqual(by_text[text]['preserve_reason'], 'nonpainting-text')
            self.assertEqual(by_text['9876543210']['kind'], 'formula')

    def test_visible_rotated_prose_and_white_text_on_dark_background_are_not_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'visible.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_text((60, 100), 'Ordinary body remains available.', fontsize=10)
                page.draw_rect((70, 140, 330, 190), fill=(0, 0, 0))
                page.insert_text((80, 165), 'White body on a dark background.', color=(1, 1, 1), fontsize=10)
                page.insert_text((40, 400), 'Rotated visible body words', rotate=90, fontsize=10)
                doc.save(source)
            plan = extract_layout(source)
            by_text = {b['text']: b for b in plan['blocks']}
            self.assertEqual(by_text['White body on a dark background.']['kind'], 'body')
            self.assertEqual(by_text['Rotated visible body words']['kind'], 'review')
            save_json(root / 'plan.json', plan)
            with self.assertRaisesRegex(ValueError, '待确认'):
                load_plan(source, root / 'plan.json')

    def test_rotated_table_label_requires_two_enclosing_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            table = [{'page': 1, 'rect': [79, 75, 501, 301], 'kind': 'table'}]
            for enclosed in (True, False):
                with self.subTest(enclosed=enclosed):
                    source = root / f'table-{enclosed}.pdf'
                    with fitz.open() as doc:
                        page = doc.new_page()
                        page.draw_line((60, 80), (500, 80))
                        page.draw_line((60, 300), (500 if enclosed else 90, 300))
                        # 检测框左沿略窄，只罩住标签字框的少量面积。
                        page.insert_text((78, 195), 'Rotated table label', rotate=90, fontsize=9)
                        page.insert_text((60, 380), 'Body text to translate.', fontsize=10)
                        doc.save(source)
                    plan_path = root / 'plan.json'
                    for modern in (True, False):
                        plan = extract_layout(source, table, paragraph=True, rotated_table_labels=modern)
                        label = next(b for b in plan['blocks'] if b['text'] == 'Rotated table label')
                        save_json(plan_path, plan)
                        if modern and enclosed:
                            self.assertEqual(label['kind'], 'table')
                            checked, units = load_plan(source, plan_path, table, paragraph=True)
                            self.assertEqual(checked, plan)
                            self.assertEqual([unit['source'] for unit in units], ['Body text to translate.'])
                        else:
                            self.assertEqual(label['kind'], 'review')
                            with self.assertRaisesRegex(ValueError, '待确认'):
                                load_plan(source, plan_path, table, paragraph=True)

    def setUp(self):
        # 几何/写入单元测试使用自有明确样例；ONNX 实测在真实论文验证中单独执行。
        self.detector = patch('paperlocale.layout_detection.detect_regions', return_value=[])
        self.detector.start()
        self.addCleanup(self.detector.stop)

    def test_cross_page_and_image_gap_is_one_logical_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = make_fixture(root)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual(len(units), 1)
            self.assertEqual(len(units[0]['blocks']), 4)
            self.assertIn('the remaining water', units[0]['source'])
            self.assertIn('the whole profile', units[0]['source'])
            self.assertNotIn('[1]', units[0]['source'])
            self.assertNotIn('Depth', units[0]['source'])
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['[1]'])

    def test_heading_in_native_body_block_keeps_size_and_weight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'heading.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'Physical mechanisms behind vertically', fontname='hebo', fontsize=12)
                page.insert_text((40, 113), 'compound drought', fontname='hebo', fontsize=12)
                page.insert_text((40, 125), 'the experiment explains the measured response.', fontsize=9)
                document.save(source)
            with fitz.open(source) as document:
                self.assertEqual(len(document[0].get_text('blocks')), 1)
            save_json(root / 'plan.json', extract_layout(source))
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual(len(units), 2)
            self.assertIn('compound drought', units[0]['source'])
            self.assertTrue(units[1]['source'].startswith('the experiment'))
            font = fitz.Font('china-s')
            heading = fit_unit(units[0], '干旱物理机制', font, None, font)
            body = fit_unit(units[1], '实验说明实测响应。', font, None, font)
            self.assertTrue(all(p['bold'] and p['font_size'] == 12 for p in heading))
            self.assertTrue(all(not p['bold'] and p['font_size'] == 9 for p in body))

    def test_source_plan_cannot_omit_duplicate_or_forge_body(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = make_fixture(root)
            for change in ('omit', 'duplicate', 'forge'):
                plan = extract_layout(source)
                if change == 'omit':
                    plan['groups'][0].pop()
                elif change == 'duplicate':
                    plan['groups'][0].append(plan['groups'][0][0])
                else:
                    plan['blocks'][0]['text'] = 'invented text'
                save_json(root / 'plan.json', plan)
                with self.assertRaises(ValueError):
                    load_plan(source, root / 'plan.json')

    def test_anchor_reorder_and_overflow_are_rejected(self):
        unit = {'anchors': [{}, {}], 'slots': [[], [], []]}
        with self.assertRaisesRegex(ValueError, '锚点'):
            fit_unit(unit, '{v1}{v0}', fitz.Font('helv'), None)
        unit = {'anchors': [], 'slots': [[{'page': 1, 'rect': [0, 0, 10, 12], 'size': 10}]]}
        with self.assertRaisesRegex(ValueError, '完整译文'):
            fit_unit(unit, 'impossiblylongword', fitz.Font('helv'), None)

    def test_restored_anchor_cannot_duplicate_closing_parenthesis(self):
        unit = {'source': 'Observed (Fig. {v0}.', 'anchors': [{'text': '3c)'}]}
        self.assertEqual(anchor_errors(unit, '观测（图 {v0}。'), [])
        self.assertTrue(anchor_errors(unit, '观测（图 {v0}）。'))

    def test_link_edge_does_not_protect_body_word_ending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                text = 'The experiment measures ecosystem functioning'
                page.insert_text((40, 100), text, fontsize=10)
                x = 40 + fitz.get_text_length(text, fontsize=10)
                page.insert_text((x, 97), '1', fontsize=6)
                page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(x - .02, 90, x + 4, 103),
                                  'uri': 'https://example.org/reference/1'})
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertIn('functioning {v0}', units[0]['source'])
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['1'])
            self.assertNotIn('writing_rect', units[0]['slots'][0][0])
            self.assertIsNone(CITATION.search('(June 2020 in Fig. 1c,d)'))
            self.assertIsNone(CITATION.search('(grant 2026AFA050)'))
            self.assertIsNotNone(CITATION.search('(Smith et al., 2020)'))

    def test_caption_continuation_in_other_column_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.insert_textbox((40, 300, 290, 360),
                                    'Fig. 1 | Soil water observations across multiple regions. '
                                    'The observations include all measured layers and their', fontsize=7)
                page.insert_textbox((310, 300, 560, 360),
                                    'responses across the measured layers.', fontsize=7)
                page.insert_textbox((40, 400, 290, 460),
                                    'A separate body paragraph describes the result.', fontsize=9)
                document.save(source)
            blocks = extract_layout(source)['blocks']
            self.assertEqual([b['kind'] for b in blocks if b['text'].startswith('responses')], ['caption'])
            self.assertEqual([b['kind'] for b in blocks if b['text'].startswith('A separate')], ['body'])

    def test_complete_inline_statistical_expression_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'statistics.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'Strong agreement (r: 0.79-0.99; p < 0.01) was observed (June 2020).', fontsize=9)
                document.save(source)
            save_json(root / 'plan.json', extract_layout(source))
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['(r: 0.79-0.99; p < 0.01)'])
            self.assertIn('June 2020', units[0]['source'])

    def test_inline_variable_keeps_base_and_subscript_together(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'where ', fontsize=10)
                x = 40 + fitz.get_text_length('where ', fontsize=10)
                page.insert_text((x, 100), 'R', fontname='heit', fontsize=9)
                x += fitz.get_text_length('R', fontname='heit', fontsize=9)
                page.insert_text((x, 102), 'n', fontsize=6)
                x += fitz.get_text_length('n', fontsize=6)
                page.insert_text((x, 100), ' denotes net radiation.', fontsize=10)
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['Rn'])
            self.assertIn('where {v0} denotes', units[0]['source'])

    def test_standalone_web_address_including_period_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'Detailed research methods are available at', fontname='hebo', fontsize=8)
                page.insert_text((40, 110), 'www.nature.com/reprints.', fontsize=8)
                document.save(source)
            plan = extract_layout(source)
            blocks = plan['blocks']
            self.assertEqual([b['kind'] for b in blocks], ['body', 'preserve'])
            self.assertTrue(blocks[1]['text'].endswith('.'))
            self.assertTrue(fitz.Rect(blocks[0]['rect']).intersects(fitz.Rect(blocks[1]['rect'])))
            save_json(Path(directory) / 'plan.json', plan)
            _, units = load_plan(source, Path(directory) / 'plan.json')
            from paperlocale.safe_text import safe_erase_rectangles
            editable = [p for u in units for slot in u['slots'] for p in slot]
            self.assertTrue(safe_erase_rectangles(editable, [blocks[1]], source))
            self.assertTrue(all(p.get('protected_rects') for p in editable))

    def test_clickable_prose_is_not_mistaken_for_reference_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'Read this additional information.', fontsize=10)
                page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(35, 85, 300, 105),
                                  'uri': 'https://example.org/supplement'})
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual(units[0]['source'], 'Read this additional information.')
            self.assertEqual(units[0]['anchors'], [])

    def test_reference_prefix_and_parentheses_remain_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                page.insert_text((40, 100), 'See (ref. 1) for the complete result.', fontsize=10)
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['(ref. 1)'])
            self.assertEqual(units[0]['source'], 'See {v0} for the complete result.')

    def test_scientific_unit_base_is_preserved_with_its_power(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            with fitz.open() as document:
                page = document.new_page()
                prefix = 'The area is 20 m'
                page.insert_text((40, 100), prefix, fontsize=10)
                x = 40 + fitz.get_text_length(prefix, fontsize=10)
                page.insert_text((x, 97), '2', fontsize=6)
                page.insert_text((x + 4, 100), ' across this region.', fontsize=10)
                document.save(source)
            plan = extract_layout(source)
            save_json(root / 'plan.json', plan)
            _, units = load_plan(source, root / 'plan.json')
            self.assertEqual([a['text'] for a in units[0]['anchors']], ['20 m2'])

    def test_transparent_image_body_conflict_cannot_silently_omit_body(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = make_fixture(root)
            # 模拟真实论文中图片大外框和视觉正文分类矛盾；不能把该正文直接算成图内文字。
            detections = [{'page': 2, 'rect': [70, 200, 190, 280], 'kind': 'plain text'}]
            plan = extract_layout(source, detections)
            save_json(root / 'plan.json', plan)
            with self.assertRaisesRegex(ValueError, '图片外框'):
                load_plan(source, root / 'plan.json', detections)

    def test_transparent_hole_retains_body_and_original_image(self):
        class BodyProvider(TranslationProvider):
            def translate(self, segments, context):
                return [Translation(s.id, '试验测量土壤水分响应。') for s in segments]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.pdf'
            rgba = Image.new('RGBA', (100, 100), (20, 100, 180, 255))
            # 非零 alpha 的四周围住透明孔洞，不能只用整张图或 alpha 外接框。
            rgba.paste((0, 0, 0, 0), (10, 10, 90, 90))
            buffer = BytesIO()
            rgba.save(buffer, format='PNG')
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.insert_image((40, 80, 560, 600), stream=buffer.getvalue())
                page.insert_text((120, 300), 'An experiment measures soil water responses.', fontsize=10)
                regions = visible_image_regions(page)
                self.assertFalse(any(fitz.Rect(r['rect']).contains(fitz.Point(300, 300)) for r in regions))
                document.save(source)
            plan = extract_layout(source)
            self.assertEqual(len([b for b in plan['blocks'] if b['kind'] == 'body']), 1)
            font = root / 'cjk.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            run = root / 'run'
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            result = run_preserved(run, provider=BodyProvider(), domain=load_domain_pack('atmospheric-science'),
                                   plan_path=None, font_file=font, dpi=72)
            self.assertEqual(result['status'], 'qa_generated')
            with fitz.open(result['rendered_pdf']) as document:
                self.assertIn('试验测量', document[0].get_text())
                self.assertNotIn('experiment', document[0].get_text())

    def test_chinese_wrap_does_not_start_next_line_with_comma(self):
        with tempfile.TemporaryDirectory() as directory:
            font = fitz.Font('china-s')
            unit = {'anchors': [], 'slots': [[
                {'page': 1, 'rect': [10, 10, 51, 28], 'size': 10, 'baseline': 24},
                {'page': 1, 'rect': [10, 35, 90, 53], 'size': 10, 'baseline': 49}]]}
            placements = fit_unit(unit, '土壤水分，影响植物。', font, None)
            self.assertEqual(''.join(p['target'] for p in placements), '土壤水分，影响植物。')
            self.assertTrue(all(not p['target'].startswith('，') for p in placements))

    def test_short_translation_reaches_original_cross_page_citation(self):
        font = fitz.Font('china-s')
        unit = {'anchors': [{'page': 2, 'rect': [210, 10, 220, 28]}], 'slots': [[
            {'page': 1, 'rect': [10, 10, 210, 28], 'size': 10},
            {'page': 1, 'rect': [10, 40, 210, 58], 'size': 10},
            {'page': 2, 'rect': [10, 10, 210, 28], 'size': 10}], []]}
        text = '土壤水分变化影响植物生长'
        placements = fit_unit(unit, text + '{v0}', font, None)
        self.assertEqual(''.join(p['target'] for p in placements), text)
        self.assertEqual(placements[0]['page'], 1)
        self.assertEqual(placements[-1]['page'], 2)
        last = placements[-1]
        end = last['origin_x'] + font.text_length(last['target'], fontsize=10)
        self.assertLess(210 - end, 1)
        self.assertLessEqual(end, 210)

    def test_corresponding_author_name_is_preserved_without_guessing_chinese(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'author.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 100), 'Correspondence and requests for materials should be addressed to', fontsize=10)
                page.insert_text((40, 125), 'Example Person.', fontsize=10)
                document.save(source)
            plan = extract_layout(source)
            author = next(b for b in plan['blocks'] if b['text'] == 'Example Person.')
            self.assertEqual(author['kind'], 'preserve')

    def test_short_author_list_and_affiliation_between_title_and_abstract_stay_original(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'front-matter.pdf'
            with fitz.open() as document:
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 90), 'Soil moisture controls ecosystem response', fontsize=18)
                page.insert_text((40, 125), 'Jane Doe1 and John Smith2*', fontsize=10)
                page.insert_text((40, 150), '1 Department of Ecology, Example University', fontsize=9)
                page.insert_text((40, 190), 'Abstract', fontsize=12)
                page.insert_text((40, 220), 'We measured daily soil moisture and ecosystem response.', fontsize=10)
                document.save(source)
            blocks = extract_layout(source)['blocks']
            self.assertEqual([b['kind'] for b in blocks],
                             ['body', 'preserve', 'preserve', 'body', 'body'])

    def test_centered_affiliations_follow_preserved_alternating_author_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'alternating-affiliations.pdf'
            with fitz.open() as document:
                page = document.new_page(width=500, height=580)
                for y, size, name, value, offset in (
                    (85, 18, 'tibo', 'An analysis of surface conditions', 0),
                    (122, 10, 'tibo', 'Emma HILL, Alan REED', 0),
                    (143, 9, 'tiit', 'Example Institute, Green Bay, France', 0),
                    (165, 10, 'tibo', 'James SHAW, Rosa KERR', 0),
                    (186, 9, 'tiit', 'Regional Prediction Center, Lake City, France', 0),
                    (208, 10, 'tibo', 'Rosa KERR', 0),
                    (229, 9, 'tiit', 'Research Institute, Green Bay, France', 0),
                    (251, 10, 'tibo', 'Alan REED', 0),
                    (272, 9, 'tiit', 'Regional Environment Agency, Lake City, France', -40),
                    (294, 10, 'tibo', 'Ellen LONG', 0),
                    (315, 9, 'tiro', 'Weather Center, Spring Lake, France', 0),
                    (337, 9, 'tiit', '(Manuscript received 12 March 2024)', 0),
                    (360, 10, 'tibo', 'Abstract', 0),
                    (383, 9, 'tiit', 'Regional Weather Agency, Clear Lake, France', 0),
                ):
                    width = fitz.Font(name).text_length(value, fontsize=size)
                    page.insert_text(((500 - width) / 2 + offset, y), value, fontsize=size, fontname=name)
                document.save(source)
            old = extract_layout(source, paragraph=True, frontmatter_after_cover=4)
            current = extract_layout(source, paragraph=True)
            self.assertEqual(current['frontmatter_revision'], 5)
            old_kinds = {b['text']: b['kind'] for b in old['blocks']}
            new_kinds = {b['text']: b['kind'] for b in current['blocks']}
            center = 'Regional Prediction Center, Lake City, France'
            self.assertEqual(old_kinds[center], 'body')
            self.assertEqual(new_kinds[center], 'preserve')
            self.assertEqual({text for text, kind in new_kinds.items() if kind != old_kinds[text]}, {center})
            for plan in (old, current):
                record = Path(directory) / 'plan.json'
                save_json(record, plan)
                self.assertEqual(load_plan(source, record, paragraph=True)[0], plan)

    def test_only_nonadvancing_spaces_are_removed(self):
        from paperlocale.source_layout import normalize_nonadvancing_spaces
        chars = [dict(c=c, origin=(x, 100)) for c, x in [('m', 40), (' ', 45), ('a', 45),
                 (' ', 50), ('i', 50), (' ', 52), ('n', 52), (' ', 57), ('2', 60), (' ', 65), ('m', 68)]]
        raw = [{'lines': [{'dir': (1, 0), 'spans': [{'chars': chars}]}]}]
        normalize_nonadvancing_spaces(raw)
        self.assertEqual(''.join(c['c'] for c in raw[0]['lines'][0]['spans'][0]['chars']), 'main 2 m')

    def test_front_matter_after_cover_preserves_names_and_legacy_plan(self):
        # PDF 封面页不等于论文首页；只保护标题与摘要之间的姓名/单位。
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'cover.pdf'
            with fitz.open() as document:
                cover = document.new_page(width=600, height=800)
                cover.insert_text((40, 90), 'VU Research Portal', fontsize=18)
                cover.insert_text((40, 125), 'Take down policy', fontsize=10)
                page = document.new_page(width=600, height=800)
                page.insert_text((40, 90), 'Soil moisture controls ecosystems', fontsize=18)
                page.insert_text((40, 125), 'Jane Doe and John Smith', fontsize=10)
                page.insert_text((40, 150), 'Department of Ecology, Example University', fontsize=9)
                page.insert_text((40, 190), 'Abstract', fontsize=12)
                page.insert_text((40, 220), 'We measured daily soil moisture and ecosystem response.', fontsize=10)
                document.save(source)
            modern = extract_layout(source, paragraph=True)
            old = extract_layout(source, paragraph=True, frontmatter_after_cover=False)
            for value in ['Jane Doe and John Smith', 'Department of Ecology, Example University']:
                self.assertEqual(next(b for b in modern['blocks'] if b['text'] == value)['kind'], 'preserve')
                self.assertEqual(next(b for b in old['blocks'] if b['text'] == value)['kind'], 'body')
            self.assertEqual(modern['frontmatter_revision'], 5)
            path = Path(directory) / 'plan.json'
            save_json(path, old)
            self.assertEqual(load_plan(source, path, paragraph=True)[0], old)

    def test_auxiliary_sections_stay_original_and_later_methods_resume(self):
        # References 之后的 Methods 仍属于正文；辅助标题和跨页内容均保护。
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'scope.pdf'
            with fitz.open() as document:
                for lines in [
                    ['Introduction', 'Main research prose is translated here.',
                     'Acknowledgements', 'We thank Example Person for assistance.'],
                    ['Funding continued on this page.', 'References',
                     'Methods', 'We measured soil moisture every day.',
                     'Data availability', 'The data are publicly available.'],
                    ['Code availability', 'The source code is deposited online.',
                     'Author contributions', 'Example Person designed the study.',
                     'Competing interests', 'The authors declare no conflicts.'],
                ]:
                    page = document.new_page(width=600, height=800)
                    for index, line in enumerate(lines):
                        page.insert_text((40, 80 + 35 * index), line, fontsize=10)
                document.save(source)
            blocks = extract_layout(source)['blocks']
            body = [b['text'] for b in blocks if b['kind'] == 'body']
            self.assertEqual(body, ['Introduction', 'Main research prose is translated here.',
                                    'Methods', 'We measured soil moisture every day.'])
            self.assertTrue(all(b['kind'] in {'preserve', 'reference'}
                                for b in blocks if b['text'] not in body))

    def test_superscript_check_excludes_body_below_but_detects_changed_anchor(self):
        # 联合外框里的句点属于正文；固定 A 和上标 1 的完整原字框仍逐一核验。
        with fitz.open() as source:
            page = source.new_page(width=100, height=100)
            page.insert_text((40, 70), 'A', fontsize=10)
            page.insert_text((60, 61), '1', fontsize=4)
            page.insert_text((60, 70), '.', fontsize=10)
            chars = [c for block in page.get_text('rawdict')['blocks'] for line in block.get('lines', [])
                     for span in line['spans'] for c in span['chars'] if c['c'] in 'A1']
            part = {'rect': list(fitz.Rect(chars[0]['bbox']) | fitz.Rect(chars[1]['bbox'])),
                    'chars': [{'rect': c['bbox'], 'origin': c['origin']} for c in chars]}
            regions = fixed_text_rectangles(part)
            self.assertEqual(len(regions), 2)
            with fitz.open(stream=source.tobytes(), filetype='pdf') as target:
                target[0].draw_rect((60, 68, 63, 73), color=None, fill=(1, 1, 1))
                def pixels(p, rect):
                    return p.get_pixmap(clip=rect, matrix=fitz.Matrix(4, 4)).samples
                self.assertNotEqual(pixels(page, part['rect']), pixels(target[0], part['rect']))
                self.assertTrue(all(pixels(page, r) == pixels(target[0], r) for r in regions))
                target[0].draw_rect((40, 65, 46, 70), color=None, fill=(1, 1, 1))
                self.assertTrue(any(pixels(page, r) != pixels(target[0], r) for r in regions))

    def test_anchor_space_metrics_do_not_cover_body_below(self):
        # 数学空格的字体框过高，但没有字形；A 和上标 1 的框不可缩小。
        part = {'rect': [40, 45, 65, 85], 'chars': [
            {'text': 'A', 'rect': [40, 50, 50, 60], 'origin': [40, 58]},
            {'text': ' ', 'rect': [50, 45, 53, 85], 'origin': [50, 58]},
            {'text': '1', 'rect': [60, 45, 65, 50], 'origin': [60, 49]}]}
        self.assertCountEqual([list(r) for r in fixed_text_rectangles(part)],
                         [[40, 50, 50, 60], [60, 45, 65, 50]])
        formula = {'kind': 'formula', 'rect': part['rect'], 'parts': [part]}
        self.assertEqual(fixed_text_rectangles(formula), fixed_text_rectangles(part))

    def test_open_bracket_can_immediately_precede_fixed_variable(self):
        unit = {'anchors': [{'page': 1, 'rect': [55, 10, 65, 28]}],
                'slots': [[{'page': 1, 'rect': [10, 10, 54, 28], 'size': 10}], []]}
        placements = fit_unit(unit, '水分（{v0}', fitz.Font('china-s'), None)
        self.assertEqual(''.join(p['target'] for p in placements), '水分（')

    def test_optional_cjk_ascii_space_does_not_force_identifier_overflow(self):
        font = fitz.Font('china-s')
        width = (font.text_length('土壤 MODEL', fontsize=10) + font.text_length('土壤MODEL', fontsize=10)) / 2
        unit = {'anchors': [], 'slots': [[{'page': 1, 'rect': [0, 0, width, 20], 'size': 10}]]}
        placements = fit_unit(unit, '土壤 MODEL', font, None)
        self.assertEqual(''.join(p['target'] for p in placements), '土壤MODEL')

    def test_range_wrap_keeps_all_digits_and_existing_dash(self):
        font = fitz.Font('china-s')
        width = font.text_length('（1981–', fontsize=10) + .2
        unit = {'anchors': [], 'slots': [[
            {'page': 1, 'rect': [0, 0, width, 20], 'size': 10},
            {'page': 1, 'rect': [0, 30, 100, 50], 'size': 10}]]}
        placements = fit_unit(unit, '（1981–2014）', font, None)
        self.assertEqual(''.join(p['target'] for p in placements), '（1981–2014）')
        self.assertEqual(placements[0]['target'], '（1981–')

    def test_wider_free_region_can_hold_more_text_than_largest_area(self):
        unit = {'anchors': [{'page': 1, 'rect': [13, 0, 20, 12]}],
                'slots': [[], [{'page': 1, 'rect': [0, 10, 115, 21], 'size': 8}]]}
        text = '土壤水分变化影响植被生长'
        placements = fit_unit(unit, '{v0}' + text, fitz.Font('china-s'), None)
        self.assertEqual(''.join(p['target'] for p in placements), text)

    def test_same_line_uses_both_sides_below_a_previous_subscript(self):
        unit = {'anchors': [{'page': 1, 'rect': [53, 0, 60, 13]}],
                'slots': [[], [{'page': 1, 'rect': [0, 10, 112, 21], 'size': 10, 'baseline': 19}]]}
        text = '土壤水分，影响生长'
        placements = fit_unit(unit, '{v0}' + text, fitz.Font('china-s'), None)
        self.assertEqual(''.join(p['target'] for p in placements), text)
        self.assertGreater(len(placements), 1)
        self.assertEqual(len({p['baseline'] for p in placements}), 1)
        self.assertLessEqual(placements[0]['rect'][2], placements[1]['rect'][0])

    def test_overlapping_citation_survives_safe_erasure_and_chinese_placement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, run = root / 'source.pdf', root / 'run'
            with fitz.open() as doc:
                page = doc.new_page()
                text = 'A complete experiment explores soil water '
                page.insert_text((40, 100), text, fontsize=10)
                # 真实出版社字体会产生此类极小字框重叠；即使肉眼近似相邻，
                # 大矩形删除仍可能删掉引用，因此必须在调用模型前阻止。
                x = 40 + fitz.get_text_length(text, fontsize=10) - .2
                page.insert_text((x, 100), '[1]', fontsize=10)
                page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(40, 90, x + 12, 104),
                                  'uri': 'https://example.org/reference/1'})
                doc.save(source)
            font = root / 'cjk.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            class ShortProvider(TranslationProvider):
                def translate(self, segments, context):
                    return [Translation(s.id, '完整研究探索土壤水分{v0}') for s in segments]
            # 本例只检查删除/回填和保护像素；独立 PDF 机器 QA 在三页完整样例中验证。
            with patch('paperlocale.preserved_workflow.qa_run'):
                result = run_preserved(run, provider=ShortProvider(), domain=load_domain_pack('atmospheric-science'),
                                       plan_path=None, font_file=font)
            with fitz.open(result['rendered_pdf']) as document:
                text = document[0].get_text()
                self.assertIn('[1]', text)
                self.assertIn('完整研究', text)
                self.assertNotIn('experiment', text)
                with fitz.open(source) as original:
                    self.assertEqual(document[0].get_links(), original[0].get_links())

    def test_complete_candidate_protects_original_and_resume_reuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, run = make_fixture(root), root / 'run'
            # PyMuPDF 自带合法 CJK 字体，CI 不依赖用户字体缓存或联网下载。
            font_file = root / 'cjk.ttf'
            font_file.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            provider = Provider()
            kwargs = dict(provider=provider, domain=load_domain_pack('atmospheric-science'),
                          plan_path=None, font_file=font_file, min_font_size=7, dpi=72)
            result = run_preserved(run, **kwargs)
            self.assertEqual(result['status'], 'qa_generated')
            self.assertEqual(provider.calls, 1)
            candidate = Path(result['rendered_pdf'])
            before = digest(candidate)
            result = run_preserved(run, **kwargs)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(digest(candidate), before)
            with fitz.open(candidate) as doc:
                self.assertIn('[1]', doc[1].get_text())
                self.assertIn('x = 2', doc[1].get_text())
                self.assertIn('Depth', doc[2].get_text())

    def test_heading_echo_is_removed_only_if_the_remaining_text_passes_contract(self):
        from paperlocale.preserved_workflow import _heading_without_source_echo

        domain = load_domain_pack('atmospheric-science')
        block = {'kind': 'body', 'parts': [{'bold': True}]}
        cases = (
            ('CONNECTING SILOS: ESTABLISHING DATA TYPES, CONTRIBUTIONS, AND SCOPE', '打通研究壁垒：明确数据类型、贡献和范围'),
            ('CONFLICT OF INTEREST STATEMENT', '利益冲突声明'),
            ('SUPPORTING INFORMATION', '补充信息（附录）'),
            ('GPP AND CO2 DATA', 'GPP和CO2数据'),
        )
        for source, target in cases:
            with self.subTest(source=source):
                unit = {'source': source, 'anchors': []}
                self.assertEqual(_heading_without_source_echo(unit, block, f'{target}（{source}）', domain,
                                                              outlined=True), target)

        for source, target in (('GPP AND CO2 DATA', 'GPP数据'), ('GPP AND CO2 DATA', 'CO2数据'),
                               ('SCOPE MODEL', '模型（MODEL）'),
                               ('DATA TYPES, CONTRIBUTIONS, AND SCOPE, the model', '数据类型、贡献和模型'),
                               ('DATA FOR 10 mm', '数据')):
            with self.subTest(source=source, target=target):
                unit = {'source': source, 'anchors': []}
                self.assertIsNone(_heading_without_source_echo(unit, {**block, 'heading': True},
                                                               f'{target}({source})', domain))

        unit = {'source': 'SUPPORTING INFORMATION', 'anchors': []}
        echoed = '补充信息（SUPPORTING INFORMATION）'
        self.assertIsNone(_heading_without_source_echo(unit, block, echoed, domain))
        self.assertIsNone(_heading_without_source_echo(unit, {**block, 'kind': 'caption'}, echoed, domain,
                                                       outlined=True))
        self.assertIsNone(_heading_without_source_echo(unit, block, '补充信息（INFORMATION）', domain, outlined=True))
        self.assertIsNone(_heading_without_source_echo({'source': 'DATA {v0}', 'anchors': [{'text': 'NDVI'}]},
                                                       {**block, 'heading': True}, '数据（DATA {v0}）', domain))

    def test_invalid_refinement_has_one_persisted_correction(self):
        class InvalidProvider(TranslationProvider):
            calls = 0
            def translate(self, segments, context):
                self.calls += 1
                assert context.anchor_text[segments[0].id] == {'{v0}': '[1]'}
                text = '水分影响植物生长。' * 2000 + '{v0}' if self.calls == 1 else '水分影响植物。'
                return [Translation(s.id, text) for s in segments]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, run = make_fixture(root), root / 'run'
            font = root / 'cjk.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            provider = InvalidProvider()
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, '科学内容校验'):
                    run_preserved(run, provider=provider, domain=load_domain_pack('atmospheric-science'),
                                  plan_path=None, font_file=font)
            self.assertEqual(provider.calls, 3)  # 首译、精炼、明确错误的一次纠正；恢复不再调用。
            self.assertFalse((run / 'render_output' / 'translated.pdf').exists())

    def test_oversized_translation_never_publishes_partial_candidate(self):
        class LongProvider(TranslationProvider):
            calls = 0
            def translate(self, segments, context):
                self.calls += 1
                return [Translation(s.id, '水分影响植物生长。' * 2000 + '{v0}') for s in segments]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, run = make_fixture(root), root / 'run'
            font_file = root / 'cjk.ttf'
            font_file.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            provider = LongProvider()
            for attempt in range(2):
                with self.assertRaisesRegex(ValueError, '完整译文'):
                    run_preserved(run, provider=provider, domain=load_domain_pack('atmospheric-science'),
                                  plan_path=None, font_file=font_file, min_font_size=7)
            self.assertEqual(provider.calls, 2)  # 首译与一次精炼；恢复不能再次调用。
            self.assertFalse((run / 'render_output' / 'translated.pdf').exists())
            self.assertTrue((run / 'translations.jsonl').exists())
            self.assertEqual(load_manifest(run)['status'], 'collected')


class ExtendedCitationTests(unittest.TestCase):
    def test_accented_names_keep_native_citation(self):
        for value in ('(Ruiz- Aĺvarez et al. 2021)', '(Muñoz-Sabater et al., 2021)', '(Álvarez and Müller 2020)'):
            self.assertIsNotNone(CITATION.fullmatch(value), value)
        self.assertIsNone(CITATION.fullmatch('(February 2020)'))
