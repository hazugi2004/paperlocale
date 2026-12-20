"""Wrapped native URLs keep their glyphs, hyperlink and original font size."""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan
from paperlocale.paragraph_layout import (bind_inline_glyphs, fit_paragraph, links_equal,
                                         relocate_links, wrap_citation_anchors)


class NativeUrlWrapTests(unittest.TestCase):
    def test_printed_hyphen_only_joins_complete_native_url(self):
        prefix, path = 'https://example.test/', 'status/'
        uri = prefix + path + 'QAUX-7'
        for spelling, target, covers_path, accepted in (
                ('QAUX‐7', uri, True, True),
                ('QAUX‐7', uri + '/details', True, False),
                ('QAUX‐7', uri, False, False),
                ('QAUX–7', uri, True, False)):
            with self.subTest(spelling=spelling, target=target, covers_path=covers_path), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'archive.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=430, height=340)
                    font = fitz.Font('cjk')
                    page.insert_font(fontname='Original', fontbuffer=font.buffer)
                    for y, text in ((70, 'Some public data can be obtained from this archive ('),
                                    (82, prefix),
                                    (94, path + spelling + '). Additional information follows.'),
                                    (106, 'This paragraph also describes the sources used in the study.')):
                        page.insert_text((40, y), text, fontname='Original', fontsize=9)
                    for label in (prefix, (path if covers_path else '') + spelling):
                        rect, = page.search_for(label)
                        page.insert_link({'kind': fitz.LINK_URI, 'from': rect, 'uri': target})
                    document.save(source)

                # 旧计划仍以原修订复核，原来可译的路径和占位保持不变。
                old = extract_layout(source, paragraph=True, url_groups=2)
                plan_path = source.with_suffix('.json')
                save_json(plan_path, old)
                loaded_old, _ = load_plan(source, plan_path, paragraph=True)
                self.assertEqual(loaded_old, old)
                legacy, = units_from_plan(old, paragraph=True)
                self.assertIn(path, legacy['source'])

                plan = extract_layout(source, paragraph=True)
                self.assertEqual(plan['url_group_revision'], 4)
                save_json(plan_path, plan)
                loaded_plan, _ = load_plan(source, plan_path, paragraph=True)
                self.assertEqual(loaded_plan, plan)
                unit, = units_from_plan(plan, paragraph=True)
                self.assertEqual(path in unit['source'], not accepted)
                if not accepted:
                    self.assertEqual(unit['source'], legacy['source'])
                    continue
                self.assertEqual(unit['source'].count('{v0}'), 1)
                bind_inline_glyphs(source, [unit])
                anchor, = unit['anchors']
                self.assertEqual(anchor['text'], prefix + path + spelling + ')')
                self.assertEqual([f['text'] for f in anchor['url_fragments']], [prefix, path, spelling + ')'])
                placements = fit_paragraph(unit, '公开资料见（{v0}。后续有其他说明。',
                                           fitz.Font('china-s'), unit['frames'][0]['size'], None)
                with fitz.open(source) as original, fitz.open(source) as output:
                    links = relocate_links(output, original, placements)[1]
                    self.assertEqual({link['uri'] for link in links}, {uri})
                    chars = []
                    for item in placements:
                        if not (inline := item.get('inline_anchor')):
                            continue
                        for glyph in inline['glyphs']:
                            chars.append(glyph['text'])
                            rect = fitz.Rect(glyph['rect'])
                            center = (rect.tl + rect.br) * .5 + fitz.Point(item['shift'])
                            self.assertEqual(any(center in l['from'] for l in links), glyph['text'] != ')')
                self.assertEqual(''.join(chars), prefix + path + spelling + ')')

    def test_split_scheme_requires_a_complete_uri_in_adjacent_native_annotations(self):
        scheme, tail = 'https:', '//example.test/projects/data'
        uri = scheme + tail
        for case in ('complete', 'partial-prefix', 'missing-prefix', 'duplicate-prefix',
                     'different-destination', 'incomplete-uri', 'interrupted'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'split-scheme.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=430, height=340)
                    tail_y = 106 if case == 'interrupted' else 94
                    lines = [(70, 'Some public data can be obtained from this archive'), (82, '(' + scheme)]
                    if case == 'interrupted':
                        lines.append((94, 'Additional native prose intervenes.'))
                    lines.extend([(tail_y, tail + ')'), (tail_y + 12, 'See the archive for additional information.')])
                    for y, line in lines:
                        page.insert_text((40, y), line, fontname='tiro', fontsize=9)
                    target = uri + '/files' if case == 'incomplete-uri' else uri
                    prefix_box, = page.search_for(scheme)
                    tail_box, = page.search_for(tail)
                    if case == 'partial-prefix':
                        prefix_box.x1 -= 7
                    if case != 'missing-prefix':
                        page.insert_link({'kind': fitz.LINK_URI, 'from': prefix_box, 'uri': target})
                    if case == 'duplicate-prefix':
                        page.insert_link({'kind': fitz.LINK_URI, 'from': prefix_box + (0, -1, 0, 0),
                                          'uri': target})
                    page.insert_link({'kind': fitz.LINK_URI, 'from': tail_box,
                                      'uri': uri + '/other' if case == 'different-destination' else target})
                    document.save(source)

                plan_path = source.with_suffix('.json')
                legacy = extract_layout(source, paragraph=True, url_groups=3)
                save_json(plan_path, legacy)
                restored, _ = load_plan(source, plan_path, paragraph=True)
                self.assertEqual(restored, legacy)
                old_units = units_from_plan(legacy, paragraph=True)
                self.assertTrue(any('(https:' in unit['source'] for unit in old_units))
                current = extract_layout(source, paragraph=True)
                save_json(plan_path, current)
                restored, _ = load_plan(source, plan_path, paragraph=True)
                self.assertEqual(restored, current)
                units = units_from_plan(current, paragraph=True)
                if case != 'complete':
                    self.assertEqual([unit['source'] for unit in units], [unit['source'] for unit in old_units])
                    continue

                unit, = units
                self.assertNotIn(scheme, unit['source'])
                bind_inline_glyphs(source, units)
                anchor, = unit['anchors']
                self.assertEqual(anchor['text'], '(' + uri + ')')
                self.assertEqual([a['text'] for a in anchor['url_fragments']], ['(' + scheme, tail + ')'])
                placements = fit_paragraph(unit, '可在{v0}下载数据。', fitz.Font('china-s'), 9, None)
                with fitz.open(source) as original, fitz.open(source) as output:
                    expected = relocate_links(output, original, placements)[1]
                    data = output.tobytes()
                with fitz.open(stream=data, filetype='pdf') as written:
                    links = written[0].get_links()
                    self.assertEqual(len(links), 2)
                    self.assertTrue(links_equal(expected, links))
                    for link in links:
                        self.assertEqual(written.xref_get_key(link['xref'], 'A/URI'), ('string', uri))
                glyphs = []
                for item in placements:
                    if not (inline := item.get('inline_anchor')):
                        continue
                    for glyph in inline['glyphs']:
                        char = glyph['text']
                        glyphs.append(char)
                        box = fitz.Rect(glyph['rect'])
                        center = (box.tl + box.br) * .5 + fitz.Point(item['shift'])
                        self.assertEqual(sum(center in link['from'] for link in links), int(char not in '()'))
                self.assertEqual(''.join(glyphs), '(' + uri + ')')

    def test_complete_doi_with_sentence_period_outside_original_link(self):
        uri = 'https://doi.org/10.1000/fig12345'
        for matching_uri, full_box in ((True, True), (False, True), (True, False)):
            with self.subTest(matching_uri=matching_uri, full_box=full_box), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'doi-period.pdf'
                with fitz.open() as document:
                    page = document.new_page(width=350, height=300)
                    page.insert_text((40, 90), 'Extended data are available at', fontsize=9, fontname='tiro')
                    page.insert_text((40, 102), uri+'.', fontsize=9, fontname='tiro')
                    target = uri if matching_uri else uri+'9'
                    page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(130, 80, 135, 92), 'uri': target})
                    box, = page.search_for(uri)
                    if not full_box:
                        box.x1 -= 6
                    page.insert_link({'kind': fitz.LINK_URI, 'from': box, 'uri': target})
                    document.save(source)
                unit, = units_from_plan(extract_layout(source, paragraph=True), paragraph=True)
                self.assertEqual(unit['source'].count('{v0}'), 1)
                bind_inline_glyphs(source, [unit])
                anchor, = unit['anchors']
                self.assertEqual(anchor['text'], uri+'.')
                if not (matching_uri and full_box):
                    self.assertNotIn('source_url', anchor)
                    continue
                self.assertEqual(anchor['source_url'], uri)
                self.assertEqual(anchor['glyphs'][-1]['text'], '.')
                placements = fit_paragraph(unit, '本文的扩展数据见{v0}', fitz.Font('china-s'), 9, None)
                moved = [p for p in placements if 'inline_anchor' in p]
                self.assertEqual(''.join(item['inline_anchor']['text'] for item in moved), uri+'.')
                self.assertEqual({p['font_size'] for p in placements}, {9})
                self.assertEqual({p['inline_anchor']['body_baseline'] for p in moved}, {anchor['baseline']})
                with fitz.open(source) as original, fitz.open(source) as output:
                    links = relocate_links(output, original, placements)[1]
                    self.assertEqual({link['uri'] for link in links}, {uri})
                    protected_period = fitz.Rect(moved[-1]['inline_anchor']['glyphs'][-1]['rect'])
                    center = (protected_period.tl+protected_period.br)*.5+fitz.Point(moved[-1]['shift'])
                    self.assertFalse(any(center in link['from'] for link in links))

    def test_parenthesized_link_keeps_query_continuation_in_visual_reading_order(self):
        first = 'https://scholar.google.com/scholar?hl=en&as_sdt=2005&'
        middle = 'sciodt=0%2C5&cites=18403910731188548420&scipsc='
        last = '1&q=drought+AND+%28heat+OR+heatwave%29&btnG='
        uri = first+middle+last
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'parenthesized-link.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=360, height=300)
                for y, text in [(90, 'Citing articles are available at:'),
                                (102, '('+first), (114, middle), (126, last),
                                (138, 'More information follows in this paragraph.')]:
                    page.insert_text((40, y), text, fontsize=9, fontname='tiro')
                for text in (first, middle, last):
                    page.insert_link({'kind': fitz.LINK_URI, 'from': page.search_for(text)[0], 'uri': uri})
                doc.save(source)
            unit = units_from_plan(extract_layout(source, paragraph=True), paragraph=True)[0]
            bind_inline_glyphs(source, [unit])
            anchor, = unit['anchors']
            self.assertEqual(anchor['text'], '('+uri)
            first_anchor, middle_anchor, last_anchor = anchor['url_fragments']
            self.assertEqual([a['text'] for a in anchor['url_fragments']], ['('+first, middle, last])
            self.assertEqual([a['source_url'] for a in anchor['url_fragments']], [uri] * 3)
            self.assertNotIn(middle, unit['source'])
            self.assertEqual(first_anchor['baseline']-first_anchor['body_baseline'], 12)
            original_glyphs = [g for a in (first_anchor, middle_anchor, last_anchor) for g in a['glyphs']]
            placed = fit_paragraph(unit, '引用文章网址：{v0}。更多说明如下。',
                                   fitz.Font('china-s'), unit['frames'][0]['size'], None)
            baselines = []
            for item in placed:
                anchor = item.get('inline_anchor')
                actual = anchor['glyphs'][0]['origin'][1]+item['shift'][1] if anchor else item['baseline']
                self.assertAlmostEqual(actual, item['baseline'])
                baselines.append(actual)
            self.assertEqual(baselines, sorted(baselines))
            native = [p['inline_anchor'] for p in placed if 'inline_anchor' in p]
            self.assertEqual([g for a in native for g in a['glyphs']], original_glyphs)
            self.assertEqual(native[0]['text'], '(https://')
            with fitz.open(source) as original, fitz.open(source) as output:
                links = relocate_links(output, original, placed)
                self.assertEqual({link['uri'] for link in links[1]}, {uri})
                for item in placed:
                    if not (moved := item.get('inline_anchor')):
                        continue
                    shift = fitz.Point(item['shift'])
                    centers = [(box.tl + box.br) * .5 + shift for glyph in moved['glyphs']
                               if glyph['text'] != '(' for box in [fitz.Rect(glyph['rect'])]]
                    self.assertTrue(any(all(center in link['from'] for center in centers)
                                        for link in links[1]))
                with fitz.open(stream=output.tobytes(), filetype='pdf') as saved:
                    self.assertTrue(links_equal(links[1], saved[0].get_links()))

    def test_linked_url_continuation_uses_its_own_line_and_original_path_breaks(self):
        first = 'https://www.frontiersin.org/articles/10.3389/feart.2022.'
        last = '914437/full#supplementary-material'
        uri = first+last
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'supplement.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=360, height=300)
                font = fitz.Font('tiro')
                page.insert_font(fontname='Original', fontbuffer=font.buffer)
                for origin, text in [((40, 100), 'The Supplementary Material for this article can be found'),
                                     ((40, 112), 'online at: '),
                                     ((40+font.text_length('online at: ', fontsize=9), 112), first),
                                     ((40, 124), last)]:
                    page.insert_text(origin, text, fontsize=9, fontname='Original')
                for text in (first, last):
                    page.insert_link({'kind': fitz.LINK_URI, 'from': page.search_for(text)[0], 'uri': uri})
                doc.save(source)
            plan = extract_layout(source, paragraph=True)
            unit = units_from_plan(plan, paragraph=True)[0]
            bind_inline_glyphs(source, [unit])
            anchor, = unit['anchors']
            self.assertEqual(anchor['text'], uri)
            fragments = anchor['url_fragments']
            self.assertEqual([a['text'] for a in fragments], [first, last])
            self.assertEqual([a['source_url'] for a in fragments], [uri, uri])
            self.assertGreater(fragments[1]['baseline']-fragments[1]['body_baseline'], 10)
            source_glyphs = [g for a in fragments for g in a['glyphs']]
            size = unit['frames'][0]['size']
            for target in ('本文的补充材料可在线获取：{v0}', '本文补充材料网址：{v0}'):
                placed = fit_paragraph(unit, target, fitz.Font('china-s'), size, None)
                native = [p['inline_anchor'] for p in placed if 'inline_anchor' in p]
                self.assertEqual([g for a in native for g in a['glyphs']], source_glyphs)
                self.assertEqual(native[0]['text'], 'https://')
                self.assertEqual(native[-1]['body_baseline'], fragments[1]['baseline'])
                self.assertEqual({p['font_size'] for p in placed}, {size})
                with fitz.open(source) as original, fitz.open(source) as output:
                    links = relocate_links(output, original, placed)
                    self.assertGreater(len(links[1]), 2)
                    self.assertEqual({link['uri'] for link in links[1]}, {uri})

    def test_non_drawing_soft_hyphen_keeps_visible_hyphen_and_url_destination(self):
        cases = [('https://github.com/icos-', 'etc/', 'https://github.com/icos-etc/FFP-utils'),
                 ('S6HM-', 'CP8Q)', 'https://doi.org/10.18160/S6HM-CP8Q')]
        for prefix, suffix, uri in cases:
            with self.subTest(uri=uri), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)/'non-drawing-url-break.pdf'
                next_line = uri[len(prefix+suffix):] if uri.startswith(prefix+suffix) else ''
                with fitz.open() as doc:
                    page = doc.new_page(width=360, height=300)
                    font = fitz.Font('tiro')
                    page.insert_font(fontname='Original', fontbuffer=font.buffer)
                    page.insert_text((40, 88), 'This paper uses the source code available online at:',
                                     fontsize=9, fontname='Original')
                    page.insert_text((40, 100), prefix, fontsize=9, fontname='Original')
                    x = 40+font.text_length(prefix, fontsize=9)
                    # 排印层在同一原点叠画两个空格，提取层将其识别为 U+00AD。
                    for _ in range(2):
                        page.insert_text((x, 100), ' ', fontsize=9, fontname='Original')
                        ref = page.get_contents()[-1]
                        doc.update_stream(ref, b'/Span << /ActualText <FEFF00AD> >> BDC\n'
                                          +doc.xref_stream(ref)+b'\nEMC')
                    page.insert_text((x, 100), suffix, fontsize=9, fontname='Original')
                    if next_line:
                        page.insert_text((40, 112), next_line, fontsize=9, fontname='Original',
                                         color=(0, 0, 1))
                        page.insert_link({'kind': fitz.LINK_URI, 'from': page.search_for(next_line)[0],
                                          'uri': uri})
                    page.insert_text((40+font.text_length(next_line, fontsize=9), 112),
                                     ' Further information is available from the authors.',
                                     fontsize=9, fontname='Original')
                    page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(
                        39, 89, x+font.text_length(suffix.rstrip(')'), fontsize=9), 103), 'uri': uri})
                    doc.save(source)
                plan = extract_layout(source, paragraph=True, url_groups=False)
                if suffix.endswith(')'):
                    # 此样例只有跨行 DOI 的末段。把已识别的固定片段传给绑定。
                    part = next(p for b in plan['blocks'] for p in b['parts']
                                if p['text'] == prefix+'\u00ad'+suffix)
                    part['fixed'] = True
                if next_line:
                    # 复现已缓存计划将跨行网址尾段归入可翻译正文的情况。
                    part = next(p for b in plan['blocks'] for p in b['parts']
                                if p['text'].startswith(next_line))
                    part['fixed'] = False
                unit = units_from_plan(plan, paragraph=True)[0]
                bind_inline_glyphs(source, [unit])
                anchor, = unit['anchors']
                self.assertEqual(anchor['text'], prefix+'\u00ad'+suffix)
                self.assertEqual(anchor['source_url'], uri)
                self.assertEqual(''.join(g['text'] for g in anchor['glyphs']), prefix+suffix)
                self.assertEqual([g['glyph_id'] for g in anchor['glyphs'] if g['text'] == '-'],
                                 [font.has_glyph(ord('-'))])
                target = ('本文的'+next_line+'源代码可从{v0}'+next_line+'获取，作者可提供更多信息。'
                          if next_line else '本文的源代码可从{v0}获取，作者可提供更多信息。')
                placed = fit_paragraph(unit, target,
                                       fitz.Font('china-s'), unit['frames'][0]['size'], None)
                with fitz.open(source) as original, fitz.open(source) as output:
                    links = relocate_links(output, original, placed)
                    self.assertEqual({link['uri'] for link in links[1]}, {uri})
                    if next_line:
                        self.assertIn('{v0} '+next_line, unit['source'])
                        self.assertEqual(anchor['linked_continuation']['text'], next_line)
                        self.assertIn(next_line, ''.join(p['target'] for p in placed
                                                        if 'inline_anchor' not in p))
                        moved, = (p for p in placed if p.get('inline_anchor', {}).get('text') == next_line)
                        self.assertTrue(all(g['color'] == (0, 0, 1)
                                            for g in moved['inline_anchor']['glyphs']))
                        source_link = fitz.Rect(moved['inline_anchor']['source_link_rect'])
                        self.assertNotIn(source_link, [link['from'] for link in links[1]])
                        centers = [(r.tl+r.br)*.5+fitz.Point(moved['shift'])
                                   for g in moved['inline_anchor']['glyphs']
                                   for r in (fitz.Rect(g['rect']),)]
                        self.assertTrue(any(all(center in link['from'] for center in centers)
                                            for link in links[1]))
                    if suffix.endswith(')'):
                        moved, = (p for p in placed if p.get('inline_anchor'))
                        link, = links[1]
                        centers = [(rect.tl+rect.br)*.5+fitz.Point(moved['shift']) for rect in
                                   (fitz.Rect(g['rect']) for g in moved['inline_anchor']['glyphs'])]
                        self.assertTrue(all(center in link['from'] for center in centers[:-1]))
                        self.assertNotIn(centers[-1], link['from'])

    def test_formula_separators_are_not_url_or_baseline_evidence(self):
        text = 'P/Q#R&S'
        glyphs = [{'text': c, 'rect': [40+i*10, 100, 50+i*10, 110], 'origin': [40+i*10, 110]}
                  for i, c in enumerate(text)]
        anchor = {'text': text, 'ink': [40, 100, 110, 110], 'glyphs': glyphs,
                  'baseline': 110, 'body_baseline': 105, 'size': 10}
        unit = {'source': 'The formula is {v0}.', 'anchors': [anchor],
                'frames': [{'rect': [40, 100, 100, 150]}]}
        anchors, tokens = wrap_citation_anchors(unit, ['{v0}'])
        self.assertEqual(anchors, [anchor])
        self.assertEqual(tokens, ['{v0}'])

    def test_fixed_url_tail_proves_its_own_baseline_and_excludes_outer_punctuation(self):
        prefix = 'https://example.test/archive/'
        suffix = 'reports(a)'
        uri = prefix + suffix
        for linked_uri, adjacent, accepted in ((uri, True, True), (uri+'x', True, False),
                                               (uri, False, False)):
            with self.subTest(linked_uri=linked_uri, adjacent=adjacent), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'fixed-url-tail.pdf'
                with fitz.open() as doc:
                    page = doc.new_page(width=350, height=260)
                    page.insert_text((40, 80), 'Observations are available from the archive:',
                                     fontname='tiro', fontsize=10)
                    page.insert_text((40, 92), prefix, fontname='tiro', fontsize=10)
                    page.insert_text((40, 104), suffix+').', fontname='tiro', fontsize=10)
                    # 出版社把完整两行及句读都放在一条原生链接注释内。
                    page.insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(39, 81, 255, 108),
                                      'uri': linked_uri})
                    doc.save(source)
                with fitz.open(source) as document:
                    parts = []
                    for block in document[0].get_text('rawdict')['blocks']:
                        for line in block.get('lines', []):
                            span, = line['spans']
                            chars = [{'text': c['c'], 'rect': c['bbox'], 'origin': c['origin']}
                                     for c in span['chars']]
                            parts.append({'page': 1, 'text': ''.join(c['text'] for c in chars),
                                          'rect': span['bbox'], 'size': span['size'],
                                          'baseline': span['origin'][1], 'chars': chars})
                prose, start, tail = parts
                unit = {'id': 'fixed-url-tail', 'kind': 'body', 'anchors': [start, tail],
                        'source': prose['text'] + ' {v0}{v1}', 'blocks': ['source'],
                        'slots': [[prose], [] if adjacent else [prose], []],
                        'frames': [{'page': 1, 'rect': [39, 68, 256, 111], 'size': 10,
                                    'leading': 12, 'weight': 85, 'bold': False, 'indent': 0}]}
                bind_inline_glyphs(source, [unit])
                self.assertEqual(start['source_url'], linked_uri)
                if not accepted:
                    self.assertNotIn('source_url', tail)
                    continue
                self.assertEqual(tail['source_url'], uri)
                placements = fit_paragraph(unit, '观测资料可见档案网站{v0}{v1}', fitz.Font('china-s'), 8, None)
                item, = [p for p in placements if p.get('inline_anchor', {}).get('text') == suffix+').']
                bound = item['inline_anchor']
                self.assertEqual(bound['body_baseline'], tail['baseline'])
                self.assertEqual(''.join(g['text'] for g in bound['glyphs']), suffix+').')
                with fitz.open(source) as original, fitz.open(source) as rendered:
                    expected = relocate_links(rendered, original, placements)[1]
                    with fitz.open(stream=rendered.tobytes(), filetype='pdf') as reopened:
                        links = reopened[0].get_links()
                        self.assertTrue(links_equal(expected, links))
                        self.assertEqual({link['uri'] for link in links}, {uri})
                    shift = fitz.Point(item['shift'])
                    centers = [(box.tl + box.br) * .5 + shift for g in bound['glyphs']
                               for box in (fitz.Rect(g['rect']),)]
                    self.assertTrue(any(all(center in link['from'] for center in centers[:-2])
                                        for link in links))
                    self.assertFalse(any(center in link['from'] for center in centers[-2:] for link in links))
