"""数学帽符定位和保护的合成回归。"""
import unittest
from unittest.mock import patch

import pymupdf as fitz

from paperlocale.diagnostics import LocatedError
from paperlocale.paragraph_layout import attach_paragraph_obstacles, fit_paragraph
from paperlocale.safe_text import verify_text_erased
from paperlocale.source_layout import _parts
from paperlocale.source_symbols import restore_wide_math_hats


HAT = '\u0302'


def raw_span(text, font, x, *, width=6):
    return {'font': font, 'size': 10, 'origin': (x, 100), 'flags': 0,
            'bbox': (x, 92, x + len(text) * width, 102),
            'chars': [{'c': c, 'origin': (x + index * width, 100),
                       'bbox': (x + index * width, 92, x + (index + 1) * width, 102)}
                      for index, c in enumerate(text)]}


def trace_span(text, font, x, *, y=100, gid=8):
    return {'font': font, 'size': 10, 'dir': (1, 0), 'type': 0, 'opacity': 1,
            'chars': [(ord(c), gid, (x + index * 6, y), (x + index * 6, y - 8, x + (index + 1) * 6, y + 2))
                      for index, c in enumerate(text)]}


def paired_trace(text, start, *, gid=4):
    return [trace_span(HAT, 'StixTwoMathExt', start, y=97.5, gid=gid),
            trace_span(text, 'STIX-BoldItalic', start)]


def exact_ink(page, chars, cache):
    x, y = chars[0]['origin']
    return [{'rect': fitz.Rect(x, y - 6, x + 12, y - 4), 'glyph_id': 5 if x == 118 else 4}]


class TracePage:
    number = 0

    def __init__(self, traces, raw):
        self.traces = traces
        self.raw = raw

    def get_texttrace(self):
        return self.traces

    def get_text(self, mode):
        return {'blocks': self.raw}


def line_with_bound_hat():
    frame = {'page': 1, 'rect': [30, 92, 100, 102], 'size': 10, 'leading': 12,
             'weight': 15, 'indent': 0, 'bold': False}
    char = {'text': HAT, 'origin': [45, 97.5], 'source_trace': {'font': 'StixTwoMathExt', 'gid': 4}}
    glyph = {'text': HAT, 'origin': [45, 97.5], 'glyph_id': 4}
    anchored_formula = {'page': 1, 'text': 'QP' + HAT, 'chars': [char], 'glyphs': [glyph],
                        'body_baseline': 100, 'ink': [45, 91, 57, 104]}
    return {'kind': 'body', 'id': 'fixture', 'source': 'A {v0} Z.', 'blocks': ['source-block'],
            'frames': [frame], 'slots': [[{'page': 1, 'baseline': 100}], []],
            'anchors': [anchored_formula]}


class WideMathHatFitTests(unittest.TestCase):
    page_bounds = {1: fitz.Rect(0, 0, 200, 200)}
    font = fitz.Font('china-s')
    target = 'A {v0} Z.'

    def test_verified_hat_retries_with_exact_vertical_ink_and_stays_on_one_line(self):
        unit = line_with_bound_hat()
        frame, = unit['frames']
        original = frame['rect'][:]
        with self.assertRaisesRegex(ValueError, '无法放入段落框'):
            fit_paragraph(unit, self.target, self.font, 10, None)
        attach_paragraph_obstacles([unit], {}, self.page_bounds)
        self.assertEqual(frame['rect'], original)
        self.assertEqual(frame['native_hat_retry']['rect'], [30, 91, 100, 104])
        placed = fit_paragraph(unit, self.target, self.font, 10, None)
        self.assertEqual(''.join(p['target'] for p in placed), self.target)
        self.assertEqual({p['baseline'] for p in placed}, {100})
        self.assertTrue(all(p['native_hat_retry'] for p in placed))
        self.assertEqual([p['shift'][1] for p in placed if p.get('inline_anchor')], [0])
        with self.assertRaisesRegex(ValueError, '固定公式/引用锚点'):
            fit_paragraph(unit, 'A Z.', self.font, 10, None)
        with self.assertRaisesRegex(ValueError, '无法放入段落框'):
            fit_paragraph(unit, self.target + ' Repeated prose' * 8, self.font, 10, None)

    def test_unwitnessed_hats_other_fonts_and_other_source_lines_do_not_retry(self):
        for change in ('wrong font', 'wrong GID', 'different anchor baseline', 'multiple source lines'):
            with self.subTest(change=change):
                unit = line_with_bound_hat()
                anchor, = unit['anchors']
                if change == 'wrong font':
                    anchor['chars'][0]['source_trace']['font'] = 'DifferentFont'
                elif change == 'wrong GID':
                    anchor['glyphs'][0]['glyph_id'] = 8
                elif change == 'different anchor baseline':
                    anchor['body_baseline'] = 100.5
                else:
                    unit['slots'][1].append({'page': 1, 'baseline': 112})
                attach_paragraph_obstacles([unit], {}, self.page_bounds)
                self.assertNotIn('native_hat_retry', unit['frames'][0])
                with self.assertRaisesRegex(ValueError, '无法放入段落框'):
                    fit_paragraph(unit, self.target, self.font, 10, None)

    def test_neighbor_editable_frame_blocks_expansion(self):
        unit = line_with_bound_hat()
        neighbor = line_with_bound_hat()
        neighbor['anchors'] = []
        neighbor['frames'][0]['rect'] = [31, 103, 101, 116]
        attach_paragraph_obstacles([unit, neighbor], {}, self.page_bounds)
        self.assertNotIn('native_hat_retry', unit['frames'][0])
        with self.assertRaisesRegex(ValueError, '无法放入段落框'):
            fit_paragraph(unit, self.target, self.font, 10, None)

    def test_fixed_ink_in_added_strip_is_checked_during_retry(self):
        unit = line_with_bound_hat()
        blocked = [30, 90, 100, 92]
        attach_paragraph_obstacles([unit], {1: [blocked]}, self.page_bounds)
        frame, = unit['frames']
        self.assertEqual(frame['obstacles'], [])
        self.assertEqual(frame['native_hat_retry']['obstacles'], [blocked])
        with self.assertRaisesRegex(ValueError, '无法放入段落框'):
            fit_paragraph(unit, self.target, self.font, 10, None)


class WideMathHatTests(unittest.TestCase):
    def test_two_hats_use_their_own_bases_instead_of_punctuation_and_prose(self):
        raw = [{'lines': [{'dir': (1, 0), 'bbox': (42, 92, 162, 102), 'spans': [
            raw_span('Index;', 'STIX-Regular', 42),
            raw_span(HAT, 'StixTwoMathExt', 77, width=0),
            raw_span('QP', 'STIX-BoldItalic', 80),
            raw_span(' and ', 'STIX-Regular', 92, width=5),
            raw_span(HAT, 'StixTwoMathExt', 115, width=0),
            raw_span('WX', 'STIX-BoldItalic', 118),
            raw_span(')', 'STIX-Regular', 130),
        ]}]}]
        page = TracePage(paired_trace('QP', 80) + paired_trace('WX', 118, gid=5), raw)
        with patch('paperlocale.source_symbols._source_anchor_glyphs', side_effect=exact_ink):
            restore_wide_math_hats(page, raw, {})
        parts = _parts(raw[0], 1, [], paragraph=True, script_geometry=11)
        hats = [(p, c) for p in parts for c in p['chars'] if 'source_trace' in c]
        self.assertEqual([(p['text'], p['fixed'], c['origin'], c['source_trace']['gid']) for p, c in hats],
                         [('QP' + HAT, True, [80, 97.5], 4), ('WX' + HAT, True, [118, 97.5], 5)])
        self.assertTrue(any(not p['fixed'] and p['text'].strip() == 'and' for p in parts))
        self.assertTrue(any(p['text'] == ')' for p in parts))

    def test_fake_or_ambiguous_hat_keeps_its_unresolved_source_record(self):
        for traces in (paired_trace('AB', 80), paired_trace('QP', 80) * 2,
                       [trace_span(HAT, 'DifferentFont', 80, y=97.5, gid=4),
                        trace_span('QP', 'STIX-BoldItalic', 80)]):
            with self.subTest(traces=traces):
                raw = [{'lines': [{'dir': (1, 0), 'bbox': (70, 92, 94, 102), 'spans': [
                    raw_span(HAT, 'StixTwoMathExt', 77, width=0), raw_span('QP', 'STIX-BoldItalic', 80),
                ]}]}]
                with patch('paperlocale.source_symbols._source_anchor_glyphs') as bind:
                    restore_wide_math_hats(TracePage(traces, raw), raw, {})
                bind.assert_not_called()
                self.assertEqual(raw[0]['lines'][0]['spans'][0]['chars'][0]['c'], HAT)

    def test_deletion_and_fixed_checks_use_real_drawing_identity(self):
        raw = [{'lines': [{'spans': [raw_span(HAT, 'StixTwoMathExt', 77, width=0)]}]}]
        page = TracePage(paired_trace('QP', 80), raw)
        part = {'page': 1, 'rect': [80, 91, 92, 99], 'chars': [
            {'text': HAT, 'origin': [80, 97.5], 'rect': [80, 91, 92, 99],
             'source_trace': {'font': 'StixTwoMathExt', 'gid': 4}},
        ]}
        verify_text_erased(page, [], [part])
        with self.assertRaises(LocatedError):
            verify_text_erased(page, [part], [])
        wrong_glyph = TracePage(paired_trace('QP', 80, gid=5), raw)
        verify_text_erased(wrong_glyph, [part], [])
        with self.assertRaises(LocatedError):
            verify_text_erased(wrong_glyph, [], [part])
