import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan
from paperlocale.source_word_boundaries import (
    has_word_gap, protect_greek_variable_subscripts, protect_terminal_unit, split_at_word_gaps,
)


class SourceWordBoundaryTests(unittest.TestCase):
    def test_protect_lowered_text_after_greek_variable(self):
        def line(base='𝜓', baseline=42.25, size=6.25, gap=0.8, source_fixed=True):
            prefix = {'c': base, 'size': 9, 'origin': (0, 40), 'bbox': (0, 32, 6, 41),
                      'fixed': source_fixed}
            chars = [prefix]
            for i, c in enumerate('soil'):
                x = 6 + gap + 2 * i
                chars.append({'c': c, 'size': size, 'origin': (x, baseline),
                              'bbox': (x, 35, x + 2, 44), 'fixed': False})
            chars.append({'c': ',', 'size': 9, 'origin': (15, 40), 'bbox': (15, 38, 17, 43),
                          'fixed': False})
            return chars

        chars = line()
        protect_greek_variable_subscripts(chars, ''.join(c['c'] for c in chars))
        self.assertEqual([c['fixed'] for c in chars], [True, True, True, True, True, False])

        for kwargs in ({'base': 'x'}, {'baseline': 40}, {'size': 9}, {'gap': 3},
                       {'baseline': 37.75}, {'source_fixed': False}):
            with self.subTest(kwargs=kwargs):
                chars = line(**kwargs)
                protect_greek_variable_subscripts(chars, ''.join(c['c'] for c in chars))
                self.assertFalse(any(c['fixed'] for c in chars[1:]))

    def test_two_line_species_name_is_submitted_whole_and_old_plan_still_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'binomial.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=320, height=210)
                for y, spans in ((60, [('The common pine (', 'tiro'), ('Pi-', 'tiit')]),
                                 (72, [('nus sylvestris', 'tiit'), (' L.) showed drought-induced stress.', 'tiro')])):
                    x = 40
                    for string, font in spans:
                        page.insert_text((x, y), string, fontsize=10, fontname=font)
                        x += fitz.get_text_length(string, font, 10)
                doc.save(source)
            historical = extract_layout(source, [], paragraph=True, binomial_tails=False)
            old_path = root/'layout_plan.json'
            save_json(old_path, historical)
            restored, _ = load_plan(source, old_path, [], paragraph=True)
            self.assertEqual(restored, historical)
            fresh = extract_layout(source, [], paragraph=True)
            self.assertEqual((historical['prose_revision'], fresh['prose_revision']), (3, 4))
            old_unit, = units_from_plan(restored, paragraph=True)
            new_unit, = units_from_plan(fresh, paragraph=True)
            self.assertIn('nus', [a['text'] for a in old_unit['anchors']])
            self.assertIn('(Pinus sylvestris L.) showed drought-induced stress.', new_unit['source'])
            self.assertNotEqual(old_unit['id'], new_unit['id'])

    def test_only_qualified_binomial_continuations_leave_the_short_italic_rule(self):
        from paperlocale.source_word_boundaries import wrapped_binomial_tails

        # 两行各用正体给出普通名或命名人，双名的原斜体字形位于行末与次行行首。
        def span(text, x, y, italic=False, size=10):
            return {'font': 'Serif-Italic' if italic else 'Serif', 'flags': 2 if italic else 0,
                    'size': size, 'origin': (x, y),
                    'chars': [{'c': c, 'origin': (x+i*5, y)} for i, c in enumerate(text)]}

        def origins(stem, rest, author=' L.)', y=52, size=10, before='The tree ('):
            first = {'spans': [span(before, 20, 40), span(stem, 120, 40, True)]}
            second = {'spans': [span(rest, 20, y, True, size), span(author, 130, y)]}
            return wrapped_binomial_tails([first, second])

        self.assertEqual(origins('Pi-', 'nus sylvestris'), {(20,52), (25,52), (30,52)})
        self.assertEqual(origins('Fagus sylvat-', 'ica'), {(20,52), (25,52), (30,52)})
        self.assertEqual(origins('Prun-', 'us avium'), {(20,52), (25,52)})
        for stem, rest, kwargs in (
                ('Capsella bursa-', 'pastoris', {}),  # 合法的带连字符种加词。
                ('Ribes uva-', 'crispa', {}), ('drought-', 'induced', {}),
                ('x-', 'nus', {}), ('Fagus sylvat-', 'ica', {'author': ' + y = z'}),
                ('Pi-', 'nus sylvestris', {'size': 7}), ('Pi-', 'nus sylvestris', {'y': 75}),
                ('Pi-', 'nus sylvestris', {'before': 'The ratio '}),
                ('Fagus sylvat−', 'ica', {})):
            with self.subTest(stem=stem, rest=rest, **kwargs):
                self.assertFalse(origins(stem, rest, **kwargs))

    def test_justified_words_before_a_variable_remain_translatable(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'justified.pdf'
            with fitz.open() as doc:
                page = doc.new_page(width=420, height=380)
                rows = [(100, 'The median average', 'ΔGPP'),
                        (160, 'positive lagged correlations between GPP and', 'SCEI')]
                # 正文词之间有约一个字号的实际留白；基字与下标则紧邻。
                for y, prose, variable in rows:
                    x = 35
                    for word in prose.split():
                        page.insert_text((x, y), word, fontname='tiro', fontsize=10)
                        x += fitz.get_text_length(word, fontname='tiro', fontsize=10) + 9.4
                    if variable.startswith('Δ'):
                        page.insert_text((x, y), 'Δ', fontname='china-s', fontsize=10)
                        x += 10
                        variable = variable[1:]
                    page.insert_text((x, y), variable, fontname='tiro', fontsize=10)
                    x += fitz.get_text_length(variable, fontname='tiro', fontsize=10)
                    page.insert_text((x, y + 2), 'CDHE', fontname='tiro', fontsize=7)
                doc.save(source)

            modern = units_from_plan(extract_layout(source, paragraph=True), paragraph=True)
            text = ' '.join(u['source'] for u in modern)
            self.assertIn('The median average {v', text)
            self.assertIn('positive lagged correlations between GPP and {v', text)
            anchors = [a for u in modern for a in u['anchors']]
            self.assertEqual([a['text'] for a in anchors], ['ΔGPPCDHE', 'SCEICDHE'])
            for anchor in anchors:
                # 每个下标保留四个小字号源字形，逻辑空格不能出现在原字形证据中。
                self.assertEqual([c['text'] for c in anchor['chars'][-4:]], list('CDHE'))
                self.assertGreater(anchor['chars'][-1]['origin'][1], anchor['chars'][0]['origin'][1])

            old = extract_layout(source, paragraph=True, script_geometry=4)
            # 旧识别把整行锁定，纯锚点行甚至会直接归入公式而不建待译段。
            old_anchors = [p['text'] for block in old['blocks'] for p in block['parts'] if p['fixed']]
            self.assertIn('ThemedianaverageΔGPPCDHE', old_anchors)
            self.assertIn('positivelaggedcorrelationsbetweenGPPandSCEICDHE', old_anchors)

    def test_tight_script_joins_and_plain_units_keep_their_boundaries(self):
        def line(text, x, y, size):
            chars = [{'c': c, 'origin': (x + i * 4, y),
                      'bbox': (x + i * 4, y - size, x + (i + 1) * 4, y)}
                     for i, c in enumerate(text)]
            return {'spans': [{'size': size, 'chars': chars}]}

        self.assertFalse(has_word_gap(line('t−', 20, 100, 6), line('Ta', 28.04, 100, 6)))
        self.assertFalse(has_word_gap(line('GPP', 20, 100, 9), line('CDHE', 34, 102, 6)))
        self.assertFalse(has_word_gap(line('gC', 20, 100, 9), line('m', 34, 100, 9)))
        self.assertFalse(has_word_gap(line('median', 20, 100, 9), line('s', 44.1, 100, 9)))

    def test_word_boundary_views_reuse_the_original_spans(self):
        spans = [{'chars': ['a']}, {'_word_gap_before': True, 'chars': ['b']},
                 {'chars': ['c']}]
        pieces = list(split_at_word_gaps({'spans': spans}))
        self.assertEqual([len(line['spans']) for line in pieces], [1, 2])
        self.assertTrue(all(projected is original for projected, original in zip(
            (s for line in pieces for s in line['spans']), spans)))

    def test_unit_exponent_before_a_widely_spaced_preposition(self):
        def span(value, x, y, size):
            return {'size': size, 'chars': [{'c': c, 'origin': (x+3*i, y),
                    'bbox': (x+3*i, y-size, x+3*(i+1), y)} for i,c in enumerate(value)]}

        left = {'spans': [span('d', 20, 100, 9), span('−1', 23, 96.5, 5.6)]}
        # 在原文 d⁻¹ 与 in 之间留白约 8 pt。与它同样宽的单位间距不构成正文词界。
        def gap(word, x=37, y=100):
            return has_word_gap(left, {'spans': [span(word, x, y, 9)]}, after_exponent=True)
        self.assertTrue(gap('in'))
        self.assertFalse(has_word_gap(left, {'spans': [span('in', 37, 100, 9)]}))
        self.assertFalse(gap('kg'))
        self.assertFalse(gap('in', x=29.1))
        self.assertFalse(gap('in', y=103))

    def test_geometry_identifies_the_complete_compound_unit(self):
        # 原 PDF 丢失空格；末端已有脚标字形证据。只将解析出的单位及幂
        # 保持成原字形，前面的普通词不能因量纲解析而被冻结。
        chars = []
        for token, start, y, size in [('to', 0, 100, 9), ('gC', 16, 100, 9),
                ('m', 32, 100, 9), ('−2', 35, 96.5, 5.6),
                ('d', 49, 100, 9), ('−1', 52, 96.5, 5.6)]:
            for i,c in enumerate(token):
                x = start + i*3
                chars.append({'c': c, 'size': size, 'fixed': size < 9,
                              'bbox': (x, y-size, x+3, y), 'origin': (x,y)})
        protect_terminal_unit(chars)
        self.assertEqual(''.join(c['c'] for c in chars if c['fixed']), 'gCm−2d−1')

    def test_single_subscript_with_upright_comma_label_and_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root/'subscript.pdf'
            with fitz.open() as doc:
                page = doc.new_page()
                # ref 与 i, 紧贴、同字号、同基线，后续正文恢复常规字体。
                for y, label, ref_y, ref_size, gap in [
                        (100, 'ref', 102, 7.5, 0), (150, 'avg', 152, 7.5, 0),
                        (200, 'ref', 200, 10, 0), (250, 'ref', 252, 7.5, 7)]:
                    x = 30
                    for word, font, size, baseline in [('The reference ', 'tiro', 10, y),
                            ('D', 'tiit', 10, y), ('i,', 'tiit', 7.5, y+2),
                            (label, 'tiro', ref_size, ref_y), (' represents area.', 'tiro', 10, y)]:
                        if word == label:
                            x += gap
                        page.insert_text((x,baseline), word, fontname=font, fontsize=size)
                        x += fitz.get_text_length(word, fontname=font, fontsize=size)
                doc.save(path)

            def fixed(plan):
                return [p for block in plan['blocks'] for p in block['parts'] if p['fixed']]

            plan = extract_layout(path, paragraph=True)
            anchors = [p for p in fixed(plan) if p['text'].strip() in ('Di,ref','Di,avg')]
            self.assertEqual([a['text'].strip() for a in anchors], ['Di,ref','Di,avg'])
            self.assertEqual([c['origin'][1] for c in anchors[0]['chars'][-3:]], [102]*3)
            for revision in range(6):
                old = extract_layout(path, paragraph=True, script_geometry=revision)
                self.assertFalse(any('Di,ref' in p['text'] for p in fixed(old)))
                checkpoint = root/'previous.json'
                save_json(checkpoint, old)
                self.assertEqual(load_plan(path, checkpoint, paragraph=True)[0], old)
