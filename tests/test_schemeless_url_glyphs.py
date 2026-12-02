"""无协议数据库网址跨行时，源 PDF 动作、可见连字和目标页热区须一致。"""
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.paragraph_layout import bind_inline_glyphs, fit_paragraph, links_equal, relocate_links
from paperlocale.source_layout import extract_layout, units_from_plan


URI = 'www.europe-fluxdata.eu'


def source_pdf(path, *, is_uri, prefix='www.'):
    uri = prefix + 'europe-fluxdata.eu'
    with fitz.open() as doc:
        page = doc.new_page(width=360, height=260)
        font = fitz.Font('tiro')
        page.insert_font(fontname='Original', fontbuffer=font.buffer)
        for baseline, line in ((90, 'The database is available from '+prefix),
                               (102, 'europe-ﬂuxdata.eu. Further information is provided here.')):
            page.insert_text((40, baseline), line, fontname='Original', fontsize=9)
        for label, baseline in ((prefix, 90), ('europe-ﬂuxdata.eu', 102)):
            rect, = [box for box in page.search_for(label) if box.y0 < baseline < box.y1]
            action = {'kind': fitz.LINK_URI, 'uri': uri} if is_uri else {'kind': fitz.LINK_LAUNCH, 'file': uri}
            page.insert_link({**action, 'from': rect})
        doc.new_page(width=360, height=260)
        doc.save(path)


class SchemelessUrlGlyphsTests(unittest.TestCase):
    def test_wrapped_ligature_url_moves_every_glyph_and_action_to_next_page(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'wrapped.pdf'
            source_pdf(source, is_uri=True)
            # 旧计划仍可依自己的修订号还原原占位符和源文本。
            old = extract_layout(source, paragraph=True, url_groups=1)
            legacy, = units_from_plan(old, paragraph=True)
            self.assertIn('www. europe-', legacy['source'])
            plan = extract_layout(source, paragraph=True)
            unit, = units_from_plan(plan, paragraph=True)
            self.assertEqual(plan['url_group_revision'], 2)
            self.assertEqual(old['url_group_revision'], 1)
            self.assertIn('{v0}', unit['source'])
            self.assertNotIn('www.', unit['source'])
            bind_inline_glyphs(source, [unit])
            anchor, = unit['anchors']
            fragments = anchor['url_fragments']
            self.assertEqual([g['text'] for g in fragments], ['www.', 'europe-ﬂuxdata.eu'])
            self.assertEqual([g['source_url'] for g in fragments], [URI, URI])
            # 源页两行变为目标页同一行。目标正文的文字自然控制地址起点。
            for frame in unit['frames']:
                frame['page'] = 2
            items = fit_paragraph(unit, '数据库可在{v0}查询。', fitz.Font('china-s'),
                                  unit['frames'][0]['size'], None)
            placed = [p for p in items if 'inline_anchor' in p]
            self.assertEqual(len({p['baseline'] for p in placed}), 1)
            with fitz.open(source) as original, fitz.open(source) as candidate:
                expected = relocate_links(candidate, original, items)
                data = candidate.tobytes()
            with fitz.open(stream=data, filetype='pdf') as written:
                self.assertEqual(written[0].get_links(), [])
                links = written[1].get_links()
                self.assertEqual(len(links), 2)
                self.assertTrue(links_equal(expected[2], links))
                for link in links:
                    self.assertEqual(written.xref_get_key(link['xref'], 'A/S'), ('name', '/URI'))
                    self.assertEqual(written.xref_get_key(link['xref'], 'A/URI'), ('string', URI))
                for item in placed:
                    for glyph in item['inline_anchor']['glyphs']:
                        box = fitz.Rect(glyph['rect'])
                        center = (box.tl + box.br) * .5 + fitz.Point(item['shift'])
                        self.assertTrue(any(center in link['from'] for link in links))

    def test_bare_hostname_does_not_require_a_www_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'data-host.pdf'
            source_pdf(source, is_uri=True, prefix='data.')
            unit, = units_from_plan(extract_layout(source, paragraph=True), paragraph=True)
            anchor, = unit['anchors']
            self.assertEqual([f['source_url'] for f in anchor['url_fragments']],
                             ['data.europe-fluxdata.eu']*2)

    def test_named_file_launch_with_same_spelling_is_not_treated_as_uri(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'file-launch.pdf'
            source_pdf(source, is_uri=False)
            old, = units_from_plan(extract_layout(source, paragraph=True, url_groups=1), paragraph=True)
            unit, = units_from_plan(extract_layout(source, paragraph=True), paragraph=True)
            self.assertEqual(unit['source'], old['source'])
            self.assertFalse(any(anchor.get('source_url') for anchor in unit['anchors']))
