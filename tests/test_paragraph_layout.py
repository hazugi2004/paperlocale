"""0.7.2 用户可见回归：原段落、连续排字、图注和移动引文。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as fitz

from paperlocale.source_layout import extract_layout, load_plan, save_json, fit_unit
from paperlocale.paragraph_layout import bind_inline_glyphs, compact_target
from paperlocale.diagnostics import LocatedError
from paperlocale.preserved_workflow import run_preserved
from paperlocale.providers import TranslationProvider, Translation
from paperlocale.workflow import initialize_run
from paperlocale.domains import load_domain_pack


class ParagraphTests(unittest.TestCase):
    def test_printed_line_end_dash_in_an_attested_identifier(self):
        from paperlocale.paragraph_layout import source_text, witnessed_identifiers

        first = {'text': 'a maximum ND-', 'baseline': 100, 'page': 3, 'size': 10,
                 'rect': [80,90,286,103], 'source_block': 'a', 'fixed': False}
        second = {**first, 'text': 'VImax after snowmelt', 'baseline': 112,
                  'rect': [45,102,286,115]}
        words = witnessed_identifiers([{'parts': [{'text': 'NDVImax and ERA5-Land.'}]}])
        broken = 'a maximum ND- VImax after snowmelt'
        self.assertEqual(source_text([first, second], observed_identifiers=words),
                         'a maximum NDVImax after snowmelt')
        self.assertEqual(source_text([first, second]), broken)
        for keys in (words | {'ND-VImax'}, words - {'NDVImax'}):
            self.assertEqual(source_text([first, second], observed_identifiers=keys), broken)
        for change in ({'source_block': 'b'}, {'page': 4}, {'baseline': 128},
                       {'baseline': 100, 'rect': [289,90,330,103]}):
            self.assertEqual(source_text([first, {**second, **change}], observed_identifiers=words),
                             broken)

    def test_wrapped_data_field_uses_only_adjacent_lines_of_same_paragraph(self):
        from paperlocale.paragraph_layout import source_text

        first = {'text': 'The reference variable (GPP_DT_VUT_', 'baseline': 100, 'page': 3,
                 'size': 9, 'rect': [45, 90, 289, 104], 'fixed': False, 'source_block': 'a'}
        second = {**first, 'text': 'REF), which incorporates', 'baseline': 112,
                  'rect': [45, 102, 290, 116]}
        separated = 'The reference variable (GPP_DT_VUT_ REF), which incorporates'
        connected = 'The reference variable (GPP_DT_VUT_REF), which incorporates'
        self.assertEqual(source_text([first, second]), separated)
        self.assertEqual(source_text([first, second], join_wrapped_identifiers=True), connected)
        for difference in ({'source_block': 'b'}, {'page': 4}, {'baseline': 130},
                           {'baseline': 100, 'rect': [305, 90, 420, 104]}):
            with self.subTest(difference=difference):
                self.assertEqual(source_text([first, {**second, **difference}],
                                             join_wrapped_identifiers=True), separated)
        self.assertEqual(source_text([first, {**second, 'text': 'REF and other values'}],
                                     join_wrapped_identifiers=True),
                         'The reference variable (GPP_DT_VUT_ REF and other values')

    def test_data_field_is_not_broken_by_paragraph_line_wrap(self):
        from paperlocale.paragraph_layout import fit_paragraph

        unit = {'id': 'data-field', 'source': 'Use the daytime partitioning reference variable GPP_DT_VUT_REF.',
                'anchors': [], 'frames': [{'page': 1, 'rect': [45, 80, 185, 128],
                                           'size': 10, 'bold': False, 'leading': 12,
                                           'weight': 20, 'indent': 0}]}
        target = '使用日间分割参考变量GPP_DT_VUT_REF。'
        placements = fit_paragraph(unit, target, fitz.Font('china-s'), None, None)
        written = [item['target'] for item in placements]
        self.assertGreater(len(written), 1)
        self.assertEqual(''.join(written), target)
        self.assertTrue(any('GPP_DT_VUT_REF' in line for line in written))

    def test_blank_anchor_reports_its_position_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'blank-anchor.pdf'
            with fitz.open() as doc:
                doc.new_page().insert_text((40, 100), 'Ordinary text.')
                doc.save(source)
            rect = [60, 90, 63, 103]
            unit = {
                'id': 'sample', 'source': 'Ordinary {v0} text.',
                'frames': [{'page': 1, 'rect': [40, 90, 160, 103], 'size': 10}],
                'anchors': [{
                    'page': 1, 'rect': rect, 'text': ' ',
                    'chars': [{'text': ' ', 'origin': [60, 100], 'rect': rect}],
                }],
            }
            with self.assertRaisesRegex(LocatedError, '缺少可核验字形') as error:
                bind_inline_glyphs(source, [unit])
            self.assertEqual(error.exception.category, 'source-glyph')
            self.assertEqual(error.exception.items[0]['anchor_region'], {'page': 1, 'rect': rect})

    def test_dash_items_keep_continuations_but_do_not_merge(self):
        """PDF 中紧邻的破折号列表应按条翻译，悬挂续行仍属于同一条。"""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'dash-list.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                page.insert_font(fontname='TestSerif', fontbuffer=fitz.Font('tiro').buffer)
                for x, y, value in [
                    (40, 100, '– Spatial extent of each event'),
                    (50, 112, 'and its latitude and longitude bounds.'),
                    (40, 124, '– Mean values of each indicator'),
                    (50, 136, 'and the associated maximum values.')]:
                    page.insert_text((x, y), value, fontsize=10, fontname='TestSerif')
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            blocks = {b['id']: b for b in plan['blocks']}
            paragraphs = [' '.join(blocks[i]['text'] for i in group) for group in plan['groups']]
            self.assertEqual(len(paragraphs), 2)
            self.assertIn('longitude bounds.', paragraphs[0])
            self.assertIn('maximum values.', paragraphs[1])
            self.assertTrue(all(p.startswith('– ') for p in paragraphs))

    def test_partial_math_closer_stays_attached_to_fixed_formula(self):
        from paperlocale.paragraph_layout import fit_paragraph
        anchor={'text':'t)}','ink':[90,103,104,114],'body_baseline':112}
        unit={'id':'closer','source':'{v0} and','anchors':[anchor], 'frames':[{
            'page':1,'rect':[88,100,150,130],'size':10,'bold':False,'leading':12,
            'weight':10,'indent':0,'obstacles':[[80,100,88,116]]}]}
        placed=fit_paragraph(unit,'{v0}和',fitz.Font('china-s'),None,None)
        self.assertEqual(placed[0]['shift'],[0,0])

    def test_split_url_preserves_glyphs_and_each_click_target(self):
        from paperlocale.paragraph_layout import wrap_citation_anchors,relocate_links
        text='https://example.org/search?a=1&b=2&c=3'
        glyphs=[{'text':c,'rect':[40+i*3,50,42+i*3,58]} for i,c in enumerate(text)]
        anchor={'text':text,'ink':[40,50,40+len(text)*3,58],'glyphs':glyphs,'page':1}
        unit={'anchors':[anchor],'frames':[{'rect':[40,50,40+len(text)*3,100]}]}
        anchors,tokens=wrap_citation_anchors(unit,['{v0}'])
        chunks=[anchors[int(t[2:-1])] for t in tokens]
        self.assertEqual([g for a in chunks for g in a['glyphs']],glyphs)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'links.pdf'
            with fitz.open() as doc:
                page=doc.new_page();page.insert_link({'kind':fitz.LINK_URI,'from':fitz.Rect(anchor['ink']),'uri':'https://example.org/search?a=1&b=2&c=3'});doc.save(path)
            with fitz.open(path) as source,fitz.open(path) as output:
                placements=[{'page':1,'inline_anchor':a,'shift':[0,20*(i+1)]} for i,a in enumerate(chunks)]
                expected=relocate_links(output,source,placements)
                written=fitz.open(stream=output.tobytes(),filetype='pdf')
                self.assertEqual(len(written[0].get_links()),len(chunks))
                self.assertEqual({l['uri'] for l in expected[1]},{'https://example.org/search?a=1&b=2&c=3'})
                written.close()

    def test_long_parenthesis_does_not_empty_first_frame(self):
        """跨栏括号可继续到下一框，不能为寻找括号外切点丢掉首框容量。"""
        from paperlocale.paragraph_layout import fit_paragraph, frame_boundary
        target = '说明（' + '甲乙丙丁戊己庚辛壬癸' * 6 + '）。'
        self.assertEqual(frame_boundary(list(target), 50, []), 50)
        unit = {'id': 'long-parenthesis', 'source': target, 'anchors': [], 'frames': [
            {'page': 1, 'rect': [0, 0, 100, 75], 'size': 10, 'bold': False,
             'leading': 12, 'weight': 50, 'indent': 0},
            {'page': 2, 'rect': [0, 0, 100, 30], 'size': 10, 'bold': False,
             'leading': 12, 'weight': len(target)-50, 'indent': 0}]}
        placed = fit_paragraph(unit, target, fitz.Font('china-s'), 10, None)
        self.assertEqual(''.join(p['target'] for p in placed), target)
        self.assertEqual({p['page'] for p in placed}, {1, 2})

    def test_large_first_line_offset_keeps_space_for_inline_formula_fragments(self):
        from paperlocale.paragraph_layout import fit_paragraph
        unit={'id':'after-formula','source':'A complete paragraph.','anchors':[], 'frames':[{
            'page':1,'rect':[50,100,290,160],'size':10,'bold':False,'leading':12,
            'weight':30,'indent':120}]}
        placed=fit_paragraph(unit,'This is a complete paragraph after a formula.',fitz.Font('china-s'),None,None)
        self.assertEqual(placed[0]['origin_x'],170)
        self.assertTrue(all(p['rect'][0]>=170 for p in placed if p['baseline']==placed[0]['baseline']))
        self.assertTrue(any(p['origin_x']==50 for p in placed[1:]))

    def test_paragraph_skips_fixed_formula_without_losing_text(self):
        """段落框首行被公式占满时，从下一条可用行完整排字，不覆盖公式。"""
        from paperlocale.paragraph_layout import fit_paragraph
        obstacle = fitz.Rect(0,0,150,16)
        unit = {'id':'blocked','source':'Hello world','anchors':[], 'frames':[{
            'page':1,'rect':[0,0,150,80],'size':10,'bold':False,'leading':12,
            'weight':11,'indent':0,'obstacles':[list(obstacle)]}]}
        placed = fit_paragraph(unit,'Hello world',fitz.Font('china-s'),None,None)
        self.assertEqual(''.join(p['target'] for p in placed),'Hello world')
        self.assertTrue(all(not fitz.Rect(p['rect']).intersects(obstacle) for p in placed))

    def test_horizontal_glyph_overhang_stays_in_frame_and_clear_of_obstacles(self):
        from paperlocale.font_geometry import line_ink
        from paperlocale.paragraph_layout import fit_paragraph

        font = fitz.Font('china-s')
        frame = {'page': 1, 'rect': [20, 20, 80, 32], 'size': 10, 'bold': False,
                 'leading': 12, 'weight': 1, 'indent': 0}
        unit = {'id': 'ink', 'source': 'j', 'anchors': [], 'frames': [frame]}
        left = line_ink(font, 'j', 10)[0]
        self.assertLess(left, 0)
        for obstacle in (None, [20, 20, 26, 32]):
            with self.subTest(obstacle=obstacle):
                frame['obstacles'] = [obstacle] if obstacle else []
                placed, = fit_paragraph(unit, 'j', font, 10, None)
                edge = obstacle[2] if obstacle else frame['rect'][0]
                self.assertAlmostEqual(placed['origin_x'] + left, edge, delta=.002)
                self.assertEqual(placed['target'], 'j')

        # f 的右侧墨迹超出进宽。框只够容纳进宽时，不能把越界字形写出去。
        advance = font.text_length('f', fontsize=10)
        right = line_ink(font, 'f', 10)[2]
        self.assertGreater(right, advance)
        frame['obstacles'] = []
        frame['rect'][2] = frame['rect'][0] + (advance + right)/2
        with self.assertRaisesRegex(ValueError, '无法放入段落框'):
            fit_paragraph(unit, 'f', font, 10, None)
        frame['rect'][2] = frame['rect'][0] + right
        placed, = fit_paragraph(unit, 'f', font, 10, None)
        self.assertAlmostEqual(placed['origin_x'] + right, frame['rect'][2])

    def test_full_width_citation_wraps_without_losing_original_glyphs(self):
        from paperlocale.paragraph_layout import fit_paragraph
        text='(Smith et al. 2020; Wang et al. 2021)'
        width=len(text)*3
        glyphs=[{'text':c, 'origin':[i*3,8], 'rect':[i*3,0,i*3+2,8]} for i,c in enumerate(text)]
        anchor={'text':text, 'ink':[0,0,width-1,8], 'baseline':8, 'size':10, 'body_baseline':20,
                'glyphs':glyphs, 'page':1}
        unit={'id':'citation','source':'{v0}.','anchors':[anchor], 'frames':[{
            'page':1,'rect':[0,0,width+1,50],'size':10,'bold':False,'leading':12,
            'weight':40,'indent':0}]}
        placed=fit_paragraph(unit,'{v0}。',fitz.Font('china-s'),None,None)
        citations=[p['inline_anchor'] for p in placed if 'inline_anchor' in p]
        replayed=[g for citation in citations for g in citation['glyphs']]
        self.assertEqual(replayed,glyphs)
        self.assertEqual({citation['body_baseline'] for citation in citations}, {8})
        self.assertEqual(placed[-1]['target'],'。')
        self.assertTrue(all(p['rect'][2]<=width+1 for p in placed))
        self.assertEqual(unit['anchors'],[anchor])

    def test_table_footnote_superscript_clearance_does_not_report_false_overflow(self):
        """表格外框侵入不足1pt时，上标高度参与避让，注释仍在原框完整排下。"""
        from paperlocale.paragraph_layout import fit_paragraph
        anchor={'text':'b','ink':[20,0,23,4],'body_baseline':7.2}
        unit={'id':'note','source':'Note {v0} text.','anchors':[anchor], 'frames':[{
            'page':1,'rect':[0,10,200,22.4],'size':7.17,'bold':False,'leading':8.6,
            'weight':20,'indent':0,'obstacles':[[-1,0,201,10.52]]}]}
        target='注：{v0}平均气温。'
        placed=fit_paragraph(unit,target,fitz.Font('china-s'),None,None)
        self.assertEqual(''.join(p['target'] for p in placed),target)
        self.assertEqual(placed[0]['font_size'],7.17)
        self.assertTrue(all(p['rect'][1]>10.52 and p['rect'][3]<=22.4 for p in placed))

    def test_wide_figure_edge_does_not_split_caption_with_large_gap(self):
        from paperlocale.paragraph_layout import fit_paragraph
        unit={'id':'caption','source':'A complete caption.','anchors':[], 'frames':[{
            'page':1,'rect':[0,10,200,60],'size':10,'bold':False,'leading':12,
            'weight':20,'indent':0,'obstacles':[[25,0,180,12]]}]}
        placed=fit_paragraph(unit,'A complete caption.',fitz.Font('china-s'),None,None)
        self.assertEqual(''.join(p['target'] for p in placed),'A complete caption.')
        self.assertAlmostEqual(placed[0]['rect'][0],0)
        self.assertTrue(all(p['rect'][1]>12 for p in placed))
        self.assertTrue(all(b['rect'][0]-a['rect'][2]<4 for a,b in zip(placed,placed[1:])))

    def test_sidebar_bullets_keep_continuations_before_main_column(self):
        from paperlocale.paragraph_layout import paragraph_groups
        def block(key,text,x,y,width):
            return {'id':key,'kind':'body','page':1,'page_width':600,
                    'rect':[x,y,x+width,y+10],'text':text,
                    'parts':[{'text':text,'bold':False,'fixed':False,'size':10,
                              'rect':[x,y,x+width,y+10]}]}
        blocks=[block('a','• Changes increased rapidly after the',30,100,120),
                block('main','This main-column paragraph has a distinct reading order.',180,101,390),
                block('year','1990s',30,112,30),
                block('next','• The relative contributions vary',30,124,120),
                block('tail','with regions and seasons',30,136,120)]
        self.assertEqual(paragraph_groups(blocks),[['a','year'],['next','tail'],['main']])

    def test_reference_union_does_not_hide_sidebar_acknowledgements(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'sidebar.pdf'
            with fitz.open() as doc:
                page=doc.new_page(width=600,height=800)
                page.insert_text((180,270),'References',fontsize=10)
                page.insert_text((180,290),'Example, A. (2021). Research. Journal 1, 2.',fontsize=10)
                page.insert_text((30,270),'Acknowledgments',fontsize=8)
                page.insert_text((30,282),'We thank the editors.',fontsize=8)
                doc.save(source)
            refs=[{'page':1,'rect':[29,250,580,700]}]
            with patch('paperlocale.source_layout._reference_geometry',return_value=(None,None,None,refs)):
                plan=extract_layout(source,paragraph=True)
            block=next(b for b in plan['blocks'] if 'We thank' in b['text'])
            self.assertEqual(block['kind'],'body')
            self.assertTrue(all(not fitz.Rect(r['rect']).intersects(fitz.Rect(block['rect']))
                for r in plan['protected_regions'] if r['kind']=='reference'))

    def test_protected_region_does_not_include_adjacent_caption_pixel(self):
        """保护框外的图注像素不触发重放，框内仅1级色差仍必须被发现。"""
        from PIL import Image
        from paperlocale.safe_text import region_pixels
        source = Image.new('RGB',(30,30),'white')
        changed = source.copy()
        rect = [2,2,10,10.2]
        changed.putpixel((6,20),(0,0,0))  # 中心y=10.25，位于框外。
        self.assertEqual(region_pixels(source,rect),region_pixels(changed,rect))
        changed.putpixel((6,19),(254,255,255))
        self.assertNotEqual(region_pixels(source,rect),region_pixels(changed,rect))

    def test_link_without_xref_moves_once_and_preserves_other_link(self):
        """模拟读取为xref=0的链接：跨页后旧区域消失，目标和无关链接保留。"""
        from paperlocale.paragraph_layout import relocate_links, links_equal
        with fitz.open() as seed:
            seed.new_page(); seed.new_page()
            seed[0].insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(10,20,30,30), 'uri':'https://example.org/move'})
            seed[0].insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(60,20,80,30), 'uri':'https://example.org/keep'})
            data = seed.tobytes()
        placements = [{'page':2, 'shift':[100,100], 'inline_anchor':{
            'page':1, 'ink':[10,20,30,30], 'glyphs':[{'rect':[10,20,30,30]}]}}]
        get_links = fitz.Page.get_links
        def without_xref(page):
            return [{**v, 'xref':0} for v in get_links(page)]
        with fitz.open(stream=data,filetype='pdf') as original, fitz.open(stream=data,filetype='pdf') as written:
            with patch.object(fitz.Page, 'get_links', without_xref):
                expected = relocate_links(written,original,placements)
            output = written.tobytes()
        with fitz.open(stream=output,filetype='pdf') as result:
            self.assertTrue(links_equal(expected[1],result[0].get_links()))
            self.assertTrue(links_equal(expected[2],result[1].get_links()))
            self.assertEqual(len(result[0].get_links()),1)
            self.assertEqual(len(result[1].get_links()),1)

    def test_tall_formula_box_does_not_protect_empty_space_beside_it(self):
        """同基线高竖线旁的下一行正文可删，但竖线自身仍完全受保护。"""
        from paperlocale.safe_text import fixed_text_rectangles, safe_erase_rectangles
        protected = {'page': 1, 'rect': [10, 80, 100, 120], 'chars': [
            {'text': '|', 'origin': [10, 100], 'rect': [10, 80, 12, 120]},
            {'text': 'x', 'origin': [90, 100], 'rect': [90, 92, 100, 103]}]}
        edit = {'page': 1, 'rect': [40, 104, 50, 115], 'chars': [
            {'text': 'r', 'origin': [40, 112], 'rect': [40, 104, 50, 115]}]}
        boxes = fixed_text_rectangles(protected)
        self.assertEqual(sum(r.get_area() for r in boxes), 190)
        self.assertTrue(safe_erase_rectangles([edit], [protected]))
        blocked = {**edit, 'rect': [10, 104, 12, 115], 'chars': [
            {'text': 'r', 'origin': [10, 112], 'rect': [10, 104, 12, 115]}]}
        with self.assertRaisesRegex(ValueError, '没有安全删除范围'):
            safe_erase_rectangles([blocked], [protected])

    def test_panel_title_inside_figure_is_not_translated_as_caption(self):
        """相交面板标题保持原图；明确图注及图外无标签图注仍可翻译。"""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'source.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                for y, text in [(100, 'ERA5 average index'),
                                (200, 'Figure 1. Annual values.'),
                                (300, 'Annual average values.')]:
                    page.insert_text((40, y), text, fontsize=10)
                doc.save(source)
            detections = [dict(page=1, kind='figure_caption', rect=[35,y-12,350,y+3])
                          for y in (100,200,300)]
            detections += [dict(page=1, kind='figure', rect=[35,y-1,400,y+60])
                           for y in (100,200)]
            plan = extract_layout(source, detections, paragraph=True)
            kinds = {b['text']: b['kind'] for b in plan['blocks']}
            self.assertEqual(kinds['ERA5 average index'], 'figure')
            self.assertEqual(kinds['Figure 1. Annual values.'], 'caption')
            self.assertEqual(kinds['Annual average values.'], 'caption')

    def test_blank_native_line_does_not_start_paragraph(self):
        from paperlocale.paragraph_layout import starts_paragraph
        line = {'spans': [{'size': 7, 'chars': [{'c': ' '}]}]}
        self.assertFalse(starts_paragraph([line], [line], line))

    def test_control_space_requires_unique_font_position_and_width(self):
        """重叠首字母不阻止空格恢复；未知、歧义或字体不符不得被删除。"""
        from copy import deepcopy
        from paperlocale.source_layout import normalize_traced_spaces
        raw = [{'lines': [{'spans': [{'font': 'STIX-Regular', 'chars': [
            {'c': '\x07', 'origin': (40, 100), 'bbox': (40, 90, 42, 103)}]}]}]}]
        trace = {'font': 'STIX-Regular', 'dir': (1, 0), 'chars': [
            (32, 1, (40, 100), (40, 95, 42, 102)),
            (65, 30, (40, 100), (40, 95, 46, 102))]}
        valid = deepcopy(raw)
        normalize_traced_spaces(valid, [trace])
        self.assertEqual(valid[0]['lines'][0]['spans'][0]['chars'][0]['c'], ' ')
        for traces in ([], [trace, trace], [{**trace, 'font': 'Other'}],
                       [{**trace, 'chars': [(32, 1, (40, 100), (40, 95, 43, 102))]}]):
            with self.subTest(traces=traces):
                unknown = deepcopy(raw)
                normalize_traced_spaces(unknown, traces)
                self.assertEqual(unknown, raw)

    def test_isolated_letter_list_marker_keeps_separator(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'list.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                p.insert_text((40,100),'a)',fontsize=10,fontname='tiro')
                p.insert_text((58,100),'All-day percentiles describe precipitation extremes.',fontsize=10,fontname='tiro')
                p.insert_text((58,112),'The continuation remains part of this numbered item.',fontsize=10,fontname='tiro')
                doc.save(source)
            plan = extract_layout(source,paragraph=True)
            blocks = {b['id']:b for b in plan['blocks']}
            self.assertEqual(len(plan['groups']),1)
            self.assertTrue(blocks[plan['groups'][0][0]]['text'].startswith('a) All-day'))

    def test_subscript_product_and_prime_stay_in_original_math_anchor(self):
        from paperlocale.source_layout import _parts
        def span(text,x,y,size,font):
            return {'font':font,'flags':4,'size':size,'origin':[x,y],
                    'chars':[{'c':c,'origin':[x+i*4,y],'bbox':[x+i*4,y-size,x+(i+1)*4,y+2]}
                             for i,c in enumerate(text)]}
        spans=[span('with ',40,100,10,'Times-Roman'),span('g',60,100,10,'Times-Italic'),
               span('′ = ',64,100,10,'Times-Roman'),span('f',80,100,10,'Times-Italic'),
               span('w',84,102,7,'Times-Italic'),span('g',88,100,10,'Times-Italic'),
               span('w',92,102,7,'Times-Italic'),span(' one finds',96,100,10,'Times-Roman')]
        parts=_parts({'lines':[{'spans':spans}]},1,[],paragraph=True)
        self.assertEqual(''.join(p['text'] for p in parts if not p['fixed']),'with  one finds')
        self.assertIn('g′ = fwgw',''.join(p['text'] for p in parts if p['fixed']))

    def test_same_baseline_math_fragments_do_not_start_a_new_paragraph(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'fragment.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                p.insert_text((40,100),'where g = f',fontsize=10,fontname='tiro')
                p.insert_text((92,102),'d',fontsize=7,fontname='tiit')
                p.insert_text((92,96),' + ',fontsize=10,fontname='tiro')
                p.insert_text((108,100),'g and further prose continues here.',fontsize=10,fontname='tiro')
                p.insert_text((40,112),'The continuation belongs to the same paragraph.',fontsize=10,fontname='tiro')
                doc.save(source)
            plan = extract_layout(source,paragraph=True)
            blocks = {b['id']:b for b in plan['blocks']}
            self.assertEqual(len(plan['groups']),1)
            text=' '.join(blocks[i]['text'] for i in plan['groups'][0])
            self.assertTrue(text.startswith('where'))
            self.assertIn('further prose',text)

    def test_two_line_regular_heading_does_not_absorb_following_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'heading.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                for x,y,text in [(40,100,'4.2.'),(65,100,'Spatial distribution of precipitation indices'),
                                 (40,112,'with 10 year return period'),
                                 (40,126.5,'Increasing rainfall was observed in this region.'),
                                 (40,138.5,'The observations support the following results.')]:
                    p.insert_text((x,y),text,fontsize=10)
                doc.save(source)
            plan = extract_layout(source,paragraph=True)
            blocks = {b['id']:b for b in plan['blocks']}
            self.assertEqual(len(plan['groups']),2)
            self.assertTrue(blocks[plan['groups'][1][0]]['text'].startswith('Increasing'))

    def test_letter_affiliations_and_long_institution_block_stay_original(self):
        from paperlocale.source_layout import _preserve_front_matter
        def block(text,y,size,parts=None):
            return {'kind':'body','page':1,'text':text,'rect':[40,y,400,y+20],
                    'parts':parts or [{'size':size,'text':text}]}
        institutions = 'a Department of Earth Science, Example University, City, Country; '*5
        blocks = [block('Precipitation extremes',50,18),
                  block('Jane Doea,b John Smithc',90,12,
                        [{'text':'Jane Doe','size':12},{'text':'a,b','size':8},
                         {'text':'John Smith','size':12},{'text':'c','size':8}]),
                  block(institutions,120,8),block('Abstract University observations support this study.',200,10)]
        _preserve_front_matter(blocks,paragraph=True)
        self.assertEqual([b['kind'] for b in blocks],['body','preserve','preserve','body'])

    def test_display_equation_separates_its_surrounding_prose(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'equation.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                p.insert_text((40,100),'The distribution changes with',fontsize=10)
                p.insert_text((100,125),'x = y + z',fontsize=10)
                # 公式后的短解释框在左边，未必横向碰到居中公式。
                p.insert_text((40,150),'where x.',fontsize=10)
                doc.save(source)
            plan = extract_layout(source,[{'page':1,'rect':[98,112,160,129],'kind':'formula'}],paragraph=True)
            blocks = {b['id']:b for b in plan['blocks']}
            self.assertEqual(len(plan['groups']),2)
            self.assertTrue(blocks[plan['groups'][1][0]]['text'].startswith('where'))

    def test_appendix_after_acknowledgements_is_translated(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'appendix.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                for i,text in enumerate(['Acknowledgements', 'We thank the contributors.',
                                         'Appendix: Theoretical analysis',
                                         'A1. All-day versus wet-day percentiles',
                                         'The conditional probability follows this equation.',
                                         'Open Access This article is distributed freely.']):
                    p.insert_text((40,80+35*i),text,fontsize=10)
                doc.save(source)
            blocks = extract_layout(source, paragraph=True)['blocks']
            self.assertEqual([b['kind'] for b in blocks],
                             ['body','body','body','body','body','preserve'])

    def test_complete_bold_appendix_title_is_recovered_from_abandon_rectangle(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'appendix.pdf'
            titles = [(45, 'Appendix A:', 'Running title', 'tibo'),
                      (125, 'Appendix B:', 'Maps of grid cells', 'tibo'),
                      (165, 'Appendix C:', 'Example with a weaker title', 'helv'),
                      (235, 'Appendix D:', 'Label in protected figure', 'tibo')]
            detections = []
            with fitz.open() as doc:
                page = doc.new_page()
                for y, prefix, title, font in titles:
                    # 不同原生字体迫使 MuPDF 保留两个跨度，复现附录编号单独排印。
                    page.insert_text((46, y), prefix + ' ', fontname='hebo', fontsize=10)
                    x1 = 46 + fitz.get_text_length(prefix + ' ', fontname='hebo', fontsize=10)
                    page.insert_text((x1, y), title, fontname=font, fontsize=10)
                    detections.append({'page': 1, 'rect': [44, y - 13, 275, y + 5], 'kind': 'abandon'})
                detections.append({'page': 1, 'rect': [42, 218, 290, 255], 'kind': 'figure'})
                doc.save(source)
            previous = extract_layout(source, detections, paragraph=True, reading_structure=6)
            current = extract_layout(source, detections, paragraph=True, reading_structure=8)
            by_text = {block['text']: block for block in current['blocks']}
            fixed = by_text['Appendix B: Maps of grid cells']
            self.assertEqual(current['reading_structure_revision'], 8)
            self.assertEqual(fixed['kind'], 'body')
            self.assertTrue(fixed['heading'])
            previous_title = next(block for block in previous['blocks'] if block['id'] == fixed['id'])
            self.assertEqual(previous_title['kind'], 'header-footer')
            self.assertTrue(any(fixed['id'] in group for group in current['groups']))
            self.assertEqual(by_text['Appendix A: Running title']['kind'], 'header-footer')
            self.assertEqual(by_text['Appendix C: Example with a weaker title']['kind'], 'header-footer')
            self.assertEqual(by_text['Appendix D: Label in protected figure']['kind'], 'figure')
            self.assertFalse(any(b['heading'] for b in by_text.values() if b['kind'] != 'body'))

    def test_numbered_bold_appendix_titles_keep_separate_page_frames(self):
        titles = ['Appendix C: Maps of low-NDVI grid cells',
                  'Appendix D: Low-NDVI events and forest disturbance']
        prose = [('Appendix E: Relative anomalies in later years', 'helv'),
                 ('See Appendix F: Maps of the study sites.', 'hebo'),
                 ('Appendix G:', 'hebo')]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'adjacent-appendices.pdf'
            with fitz.open() as doc:
                for text in titles:
                    page = doc.new_page()
                    page.insert_text((46, 160), text, fontname='hebo', fontsize=10)
                for y, (text, font) in enumerate(prose, start=3):
                    page.insert_text((46, y * 85), text, fontname=font, fontsize=10)
                doc.save(source)
            old = extract_layout(source, paragraph=True, reading_structure=7)
            path = Path(tmp) / 'old-plan.json'
            save_json(path, old)
            self.assertEqual(load_plan(source, path, paragraph=True)[0], old)
            plan = extract_layout(source, paragraph=True)
            by_text = {b['text']: b for b in plan['blocks']}
            ids = [by_text[t]['id'] for t in titles]
            self.assertTrue(any(g[:2] == ids for g in old['groups']))
            self.assertTrue(all([i] in plan['groups'] for i in ids))
            self.assertTrue(all(by_text[t]['heading'] for t in titles))
            self.assertFalse(any(by_text[t]['heading'] for t, font in prose))
            self.assertEqual(plan['protected_regions'], old['protected_regions'])

    def test_symbol_list_markers_stay_native_and_items_separate(self):
        # 用错误映射的“&”模拟出版社圆点编码。判断依据是独立符号行
        # 和悬挂几何，程序须保留源字形，不能把符号作为英文正文重排。
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'bullets.pdf'
            with fitz.open() as doc:
                p = doc.new_page()
                for y,label in [(100,'All-day percentiles describe intensity.'),
                                (136,'Frequency indices describe exceedance.')]:
                    p.insert_text((40,y),'&',fontsize=10)
                    p.insert_text((58,y),label,fontsize=10)
                    p.insert_text((58,y+12),'This is the continuation of the definition.',fontsize=10)
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            blocks = {b['id']:b for b in plan['blocks']}
            self.assertEqual(len(plan['groups']),2)
            self.assertTrue(all(b['kind']=='preserve' for b in blocks.values() if b['text']=='&'))
            self.assertTrue(all('&' not in blocks[i]['text'] for g in plan['groups'] for i in g))

    def test_normal_prose_after_subscript_is_not_frozen_as_superscript(self):
        from paperlocale.source_layout import _parts
        def span(text, x, y, size, flags, font='Times-Roman'):
            chars=[{'c':c,'origin':[x+i*5,y],'bbox':[x+i*5,y-size,x+(i+1)*5,y+2]}
                   for i,c in enumerate(text)]
            return {'font':font,'flags':flags,'size':size,'origin':[x,y],'chars':chars}
        spans=[span('k=1',40,106,7,4), span('denotes the observed series',55,100,10,5),
               span('2',185,96,7,5)]
        parts=_parts({'lines':[{'spans':spans}]},1,[],paragraph=True)
        self.assertTrue(any('denotes' in p['text'] and not p['fixed'] for p in parts))
        self.assertTrue(any(p['text']=='2' and p['fixed'] for p in parts))

    def test_wrapped_parenthesized_numbers_are_one_paragraph(self):
        from paperlocale.paragraph_layout import paragraph_groups
        from paperlocale.source_layout import load_plan, save_json, units_from_plan

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'number-series.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                for y, text in [(100, 'Sensitivity increased in two dry clusters (1 and'),
                                (112, '2) and declined elsewhere.'),
                                (160, '1) First measure the daily flux.'),
                                (172, '2) Then compare the monthly means.')]:
                    page.insert_text((40, y), text, fontsize=10, fontname='tiro')
                doc.save(source)
            old = extract_layout(source, paragraph=True, reading_structure=5)
            current = extract_layout(source, paragraph=True)
            self.assertEqual(len(old['groups']), 4)
            self.assertEqual(len(current['groups']), 3)
            self.assertIn('(1 and 2) and', units_from_plan(current, paragraph=True)[0]['source'])
            # 两物理块已经分开时，仍应只合并完整并列括注；真正的 1)、2) 分项独立。
            grouped = paragraph_groups(old['blocks'], number_series=True)
            self.assertEqual(grouped, [old['groups'][0]+old['groups'][1], *old['groups'][2:]])
            saved = Path(tmp)/'old.json'
            save_json(saved, old)
            self.assertEqual(load_plan(source, saved, paragraph=True)[0], old)

    def test_list_item_boundary_and_abbreviation_keep_complete_paragraphs(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'source.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                for x,y,text in [(40,100,'a) First definition includes all days, i.e.'),
                                 (58,112,'wet and dry days in the same reference set.'),
                                 (40,124,'b) Second definition uses only wet days.'),
                                 (58,136,'It excludes dry days from the reference set.')]:
                    page.insert_text((x,y),text,fontsize=10)
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            blocks = {b['id']: b for b in plan['blocks']}
            paragraphs = [' '.join(blocks[i]['text'] for i in g) for g in plan['groups']]
            self.assertEqual(len(paragraphs), 2)
            self.assertIn('wet and dry days', paragraphs[0])
            self.assertTrue(paragraphs[1].startswith('b)'))

    def test_year_at_line_start_is_not_a_list_item(self):
        from paperlocale.paragraph_layout import paragraph_groups
        def block(key,text,y):
            return {'id':key,'kind':'body','page':1,'rect':[40,y,350,y+10],
                    'text':text,'parts':[{'fixed':False,'size':10,'bold':False,
                                         'text':text,'rect':[40,y,350,y+10]}]}
        items=[block('a','The analysis follows Karl and Knight',90),
               block('b','(1998) and their definition of wet days.',102)]
        self.assertEqual(paragraph_groups(items),[['a','b']])

    def test_overlapping_parenthesis_continuation_keeps_native_formula_with_prose(self):
        from paperlocale.paragraph_layout import paragraph_groups

        # 源根号外框向下一正文行伸展，短右括号已被提取成后一块开头。
        left = {'id': 'a', 'kind': 'body', 'page': 5, 'rect': [46, 596, 287, 642],
                'text': 'Use a frequency f (by setting p = 2πf × √ −1',
                'parts': [{'fixed': False, 'size': 10, 'bold': False,
                           'text': 'Use a frequency f', 'rect': [46, 596, 287, 642]},
                          {'fixed': True, 'strokes': [{}]}]}
        right = {'id': 'b', 'kind': 'body', 'page': 5, 'rect': [46, 632, 287, 678],
                 'text': ') This avoids aliasing.',
                 'parts': [{'fixed': False, 'size': 9, 'bold': False,
                            'text': ') This avoids aliasing.', 'rect': [46, 632, 287, 678]}]}
        self.assertEqual(paragraph_groups([left, right]), [['a'], ['b']])
        self.assertEqual(paragraph_groups([left, right], math_closures=True), [['a', 'b']])
        self.assertEqual(paragraph_groups([left, {**right, 'page': 6}], math_closures=True),
                         [['a'], ['b']])

    def test_hanging_list_lines_form_one_frame_with_continuation_indent(self):
        from paperlocale.paragraph_layout import attach_frames
        def block(key, text, rect):
            return {'id': key, 'page': 1, 'rect': rect, 'text': text, 'kind': 'body',
                    'parts': [{'fixed': False, 'size': 10, 'bold': False,
                               'baseline': rect[3]-2, 'rect': rect, 'text': text}]}
        blocks = [block('a', 'a) All-day percentiles and supporting evidence', [40, 90, 350, 101]),
                  block('b', 'continue with the complete explanation.', [58, 103, 350, 139])]
        units = [{}]
        attach_frames(units, {'blocks': blocks, 'groups': [['a', 'b']]})
        self.assertEqual(len(units[0]['frames']), 1)
        self.assertEqual(units[0]['frames'][0]['hanging_indent'], 18)
        units[0].update(id='list', anchors=[])
        placements = fit_unit(units[0], '全日百分位数用于描述降水事件的变化，并结合完整的统计证据解释结果。'*2,
                              fitz.Font('china-s'), None)
        first = min(p['baseline'] for p in placements)
        self.assertTrue(all(p['rect'][0] >= 58 for p in placements if p['baseline'] > first))

    def test_overlapping_caption_subscript_fragments_share_one_frame(self):
        from paperlocale.diagnostics import unit_location
        from paperlocale.paragraph_layout import attach_frames, _writing_frames

        def part(text, rect, baseline, *, fixed=False):
            return {'text': text, 'rect': rect, 'baseline': baseline,
                    'size': 9, 'fixed': fixed, 'bold': False}

        def caption(key, rect, *parts):
            return {'id': key, 'page': 9, 'rect': rect, 'kind': 'caption',
                    'text': ''.join(p['text'] for p in parts), 'parts': parts}

        # 模拟图注中两个下标被 PDF 抽取器拆到后框的情况。三个框属于同一
        # 图注，后两框缩进至公式续写位置，但它们左边界仍与前框对齐。
        first = caption('a', [46, 420, 225, 432],
                        part('Figure 5. Evolution of ', [46, 423, 212, 432], 430),
                        part('P′', [212, 420, 225, 432], 430, fixed=True))
        second = caption('b', [46, 420, 548, 465],
                         part('90d and related variables', [221, 423, 370, 436], 433.5),
                         part('f′', [121, 453, 132, 465], 463, fixed=True))
        third = caption('c', [46, 453, 548.002, 487],
                        part('90d', [128, 460, 141, 468], 466.5),
                        part('are shown in the panels.', [46, 475, 410, 487], 485))
        # 图5两个首框的上边缘相同，图6的原生框有约0.00006 pt的小差异。
        for top in (420, 420.00006):
            with self.subTest(top=top):
                units = [{'id': 'caption', 'source': 'Figure 5.', 'anchors': []}]
                blocks = [first, {**second, 'rect': [46, top, 548, 465]}, third]
                attach_frames(units, {'blocks': blocks, 'groups': [['a', 'b', 'c']]})
                self.assertEqual([r['rect'] for r in unit_location(units[0])['regions']],
                                 [b['rect'] for b in blocks])
                frame, = _writing_frames(units[0]['frames'])
                self.assertEqual(frame['rect'], [46, top, 548, 487])
                self.assertEqual(frame['weight'], sum(len(b['text']) for b in blocks))

        for continued in ({**second, 'page': 10}, {**second, 'kind': 'body'},
                          {**second, 'rect': [47, 420, 548, 465]},
                          {**second, 'parts': ({**second['parts'][0], 'baseline': 442}, second['parts'][1])}):
            with self.subTest(continued=continued):
                units = [{}]
                attach_frames(units, {'blocks': [first, continued], 'groups': [['a', 'b']]})
                self.assertEqual(len(_writing_frames(units[0]['frames'])), 2)

    def test_long_author_list_remains_original_before_abstract(self):
        from paperlocale.source_layout import _preserve_front_matter
        def block(text, y, size):
            return {'kind': 'body', 'page': 1, 'text': text, 'rect': [40,y,350,y+20],
                    'parts': [{'size': size}]}
        authors = ' & '.join(['Christoph Schär1', 'Nikolina Ban1', 'Erich M. Fischer1',
                             'Jan Rajczak1', 'Jürg Schmidli2', 'Christoph Frei3',
                             'Filippo Giorgi4', 'Thomas R. Karl5', 'Xuebin Zhang6'])
        blocks = [block('Percentile indices', 50, 16), block(authors, 90, 10),
                  block('Abstract Many climate studies assess trends and projections. '*4, 160, 10)]
        _preserve_front_matter(blocks, paragraph=True)
        self.assertEqual([b['kind'] for b in blocks], ['body', 'preserve', 'body'])

    def test_caption_numbers_do_not_turn_figure_references_into_captions(self):
        from paperlocale.source_layout import CAPTION
        for text in ['Figure 1. Locations of stations.', 'Fig. 2 Impact of definition.',
                     'Fig. 1 | Soil water observations.',
                     'Table III. Test values.', 'Table IV. Test values.']:
            self.assertIsNotNone(CAPTION.match(text), text)
        for text in ['Figure 5 displays the spatial patterns.',
                     'Figure 4(e) shows the largest value.',
                     'Figure 1a and b underline the key point.']:
            self.assertIsNone(CAPTION.match(text), text)

    def test_list_number_misdetected_as_formula_does_not_block_body_deletion(self):
        from paperlocale.safe_text import safe_erase_rectangles
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source.pdf'
            with fitz.open() as doc:
                page=doc.new_page()
                page.insert_text((40,100),'(1) The correlation coefficient is calculated below.',fontsize=10)
                page.insert_text((100,160),'x = 2',fontsize=10)
                page.insert_text((300,160),'(1)',fontsize=10)
                detections=[{'page':1,'kind':'formula_caption','rect':list(r)}
                            for r in page.search_for('(1)')]
                doc.save(source)
            plan=extract_layout(source,detections,paragraph=True)
            self.assertEqual(len([p for p in plan['protected_regions'] if p['kind']=='formula']),1)
            save_json(Path(tmp)/'plan.json',plan)
            _,units=load_plan(source,Path(tmp)/'plan.json',detections,paragraph=True)
            editable=[p for u in units for s in u['slots'] for p in s]+[p for u in units for p in u['anchors']]
            protected=plan['protected_regions']+[b for b in plan['blocks'] if b['kind'] not in ('body','caption')]
            self.assertTrue(safe_erase_rectangles(editable,protected,source))

    def test_native_block_with_two_indented_paragraphs_keeps_two_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'source.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                for x,y,text in [(40,100,'A first paragraph has a complete opening sentence and'),
                                 (40,112,'continues on this second line.'),
                                 (60,124,'A second paragraph starts at the original indent and'),
                                 (40,136,'continues without a new paragraph.')]:
                    page.insert_text((x,y),text,fontsize=10)
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            self.assertEqual(len(plan['groups']),2)
            self.assertEqual([len(g) for g in plan['groups']],[1,1])

    def test_cjk_spaces_removed_but_english_words_and_units_retained(self):
        self.assertEqual(compact_target('  土 壤\n水分 model name 3 mm 改善 。 '),
                         '土壤水分model name 3 mm改善。')

    def test_frame_boundary_prefers_clause_and_keeps_parenthesized_units(self):
        from paperlocale.paragraph_layout import frame_boundary
        tokens=list('研究识别了主要因素。我们发现不同响应。')
        split=frame_boundary(tokens,11,[])
        self.assertEqual(''.join(tokens[:split]),'研究识别了主要因素。')
        tokens=['增','强','（','month','{v0}','）','；','结','果']
        self.assertEqual(frame_boundary(tokens,4,[{'text':'−1'}]),7)

    def test_frame_boundary_does_not_overfill_narrow_sidebar_line(self):
        """句读远离首行预算时按容量切分，让后续三行容纳完整译文。"""
        from paperlocale.paragraph_layout import frame_boundary, fit_paragraph
        target='未来变暖预计使DPATs转向高温干旱主导路径，加剧生态系统损失与暴露风险'
        tokens=list(target.replace('DPATs', 'D'))
        self.assertLessEqual(frame_boundary(tokens, 13, []), 16)
        unit={'id':'sidebar','source':'Future warming increases the risk', 'anchors':[], 'frames':[
            {'page':1,'rect':[41.44,225.34,142.96,232.31],'size':6.97,'bold':False,
             'leading':8.37,'indent':0,'weight':36},
            {'page':1,'rect':[41.44,234.30,150.24,259.19],'size':6.97,'bold':False,
             'leading':8.37,'indent':0,'weight':89}]}
        placed=fit_paragraph(unit,target,fitz.Font('china-s'),None,None)
        self.assertEqual(''.join(p['target'] for p in placed),target)

    def test_frame_capacity_retry_fits_wide_citation_at_original_size(self):
        from paperlocale.paragraph_layout import fit_paragraph

        anchor = {'text': '(Chu et al., 2017; Pastorello et al., 2020)',
                  'ink': [0, 1, 95, 8], 'body_baseline': 8}
        target = '已有研究说明干旱强度{v0}。'
        font = fitz.Font('china-s')
        # 一个宽引文只占一个词元。按词元比例可能挤满前框，也可能给引文留太少空间。
        for first_width, second_width, first_weight in ((81, 150, 80), (120, 120, 20)):
            with self.subTest(first_width=first_width):
                obstacle = fitz.Rect(0, 0, 10, 13)
                frames = [{'page': page, 'rect': [0, 0, width, 13], 'size': 10, 'bold': False,
                           'leading': 12, 'weight': weight, 'indent': 0,
                           'obstacles': [list(obstacle)] if page == 1 else []}
                          for page, width, weight in ((1, first_width, first_weight), (2, second_width, 20))]
                unit = {'id': 'wide-citation', 'source': 'Studies explain drought intensity {v0}.',
                        'anchors': [anchor], 'frames': frames}
                placed = fit_paragraph(unit, target, font, 10, None)
                self.assertEqual(''.join(p['target'] for p in placed), target)
                self.assertEqual({p['page'] for p in placed}, {1, 2})
                citation, = [p for p in placed if 'inline_anchor' in p]
                self.assertEqual((citation['page'], citation['inline_anchor']), (2, anchor))
                for piece in placed:
                    self.assertEqual(piece['font_size'], 10)
                    self.assertIn(fitz.Rect(piece['rect']), fitz.Rect(frames[piece['page']-1]['rect']))
                    if piece['page'] == 1:
                        self.assertFalse(fitz.Rect(piece['rect']).intersects(obstacle))

    def test_caption_translated_and_inline_citation_flows_without_holes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/'source.pdf'; run=root/'run'
            with fitz.open() as doc:
                p=doc.new_page(width=400,height=400)
                p.draw_rect((40,160,360,240),fill=(.1,.3,.6))
                p.insert_text((40,90),'The first paragraph explains water and vegetation [1].',fontsize=10)
                p.insert_link({'kind':fitz.LINK_URI,'from':p.search_for('[1]')[0], 'uri':'https://example.org/ref/1'})
                p.insert_text((40,102),'The remaining sentence explains the same result.',fontsize=10)
                p.insert_text((40,260),'Fig. 1 | Water and vegetation response.',fontsize=9)
                doc.save(source)
            font=root/'font.ttf';font.write_bytes(fitz.Font('china-s').buffer)
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            class Provider(TranslationProvider):
                def translate(self,segments,context):
                    return [Translation(s.id,'图1 | 水分与植被响应。' if 'Fig.' in s.source else
                                        '水分影响植被{v0}。') for s in segments]
            with patch('paperlocale.layout_detection.detect_regions',return_value=[]), patch('paperlocale.preserved_workflow.qa_run'):
                result=run_preserved(run,provider=Provider(),domain=load_domain_pack('ecology'),
                                     plan_path=None,font_file=font,paragraph=True)
            with fitz.open(result['rendered_pdf']) as doc:
                text=doc[0].get_text()
                self.assertNotIn('Water and vegetation response',text)
                self.assertIn('图1',text.replace('\n',''))
                self.assertIn('水分与植被响应',text.replace('\n',''))
                self.assertIn('[1]',text.replace('\n',''))
                # 引文原来在句尾约 x=270；译文只需几十点宽，应随文字左移。
                citation=doc[0].search_for('[1]')[0]
                self.assertLess(citation.x0,150)
                link=doc[0].get_links()[0]
                self.assertEqual(link['uri'],'https://example.org/ref/1')
                self.assertLess(link['from'].x0,150)
                self.assertTrue(link['from'].intersects(citation))

    def test_cross_page_frames_keep_one_translation_and_no_blank_continuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/'source.pdf'
            with fitz.open() as doc:
                doc.new_page().insert_text((40,700),'This complete source sentence continues across the boundary with',fontsize=10)
                doc.new_page().insert_text((40,90),'the remaining result and its evidence.',fontsize=10)
                doc.save(source)
            plan=extract_layout(source,paragraph=True);save_json(root/'plan.json',plan)
            _,units=load_plan(source,root/'plan.json',paragraph=True)
            self.assertEqual(len(units),1)
            placements=fit_unit(units[0],'这个完整段落跨页后仍然保持原有语义连续。',fitz.Font('china-s'),None)
            self.assertEqual({p['page'] for p in placements},{1,2})
            self.assertEqual(''.join(p['target'] for p in placements),'这个完整段落跨页后仍然保持原有语义连续。')

    def test_heading_with_regular_digits_does_not_merge_with_body(self):
        from paperlocale.paragraph_layout import paragraph_groups
        def block(key,text,parts,y):
            return {'id':key,'kind':'body','page':1,'rect':[40,y,290,y+10],
                    'text':text,'parts':parts}
        def part(text,bold,x,size=10):
            return {'text':text,'bold':bold,'fixed':False,'size':size,'rect':[x,90,x+100,100]}
        heading=block('h','Patterns during 1982–2019', [part('Patterns during ',True,40),part('1982–2019',False,180)],90)
        body=block('b','We measured the patterns of soil moisture.',[part('We measured the patterns of soil moisture.',False,40)],102)
        self.assertEqual(paragraph_groups([heading,body]),[['h'],['b']])

    def test_inline_verification_rejects_changed_glyph(self):
        from paperlocale.paragraph_layout import verify_inline
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'wrong.pdf'
            with fitz.open() as doc:
                doc.new_page().insert_text((40,100),'2',fontsize=10)
                doc.save(source)
            item={'page':1,'shift':[0,0],'inline_anchor':{'page':1,'text':'1',
                  'glyphs':[{'origin':[40,100],'size':10,'color':[0], 'text':'1'}]}}
            with self.assertRaisesRegex(ValueError,'原字形重放校验失败'):
                verify_inline(source,[item])
