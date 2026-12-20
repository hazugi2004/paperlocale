"""同一物理行的数学基字、抬高的字母及正文可分属相邻 PDF 块。"""
import copy
import unittest

import pymupdf as fitz

from paperlocale.paragraph_layout import merge_inline_parts, paragraph_groups
from paperlocale.source_layout import _join_scripted_prose_blocks, _parts
from test_enclosed_script_fragments import _span


def _line(*spans):
    rect = fitz.Rect()
    for span in spans:
        bounds = fitz.Rect()
        for char in span['chars']:
            bounds |= char['bbox']
        span['bbox'] = list(bounds)
        rect |= bounds
    return {'dir': (1, 0), 'bbox': list(rect), 'spans': list(spans)}


def _block(*lines):
    rect = fitz.Rect()
    for line in lines:
        rect |= line['bbox']
    return {'lines': list(lines), 'bbox': list(rect)}


def _with_split_variables():
    lead = _span('We use ', 20)
    base = {**_span('x', lead['chars'][-1]['bbox'][2]), 'flags': 2}
    first = _line(lead, base)
    script = {**_span('A', first['bbox'][2], 95.5, 6), 'flags': 2}
    first_tail = _line(script, _span(' to define the first state.', script['chars'][-1]['bbox'][2]))
    lead = _span('The second state begins with ', 20, 112)
    base = {**_span('y', lead['chars'][-1]['bbox'][2], 112), 'flags': 2}
    second = _line(lead, base)
    script = {**_span('b', second['bbox'][2], 107.5, 6), 'flags': 2}
    second_tail = _line(script, _span(' as another value.', script['chars'][-1]['bbox'][2], 112))
    bold = {**_span('B', 20, 124), 'flags': 16}
    lead = _span(' is described with ∆', 24, 124)
    variable = {**_span('x', lead['chars'][-1]['bbox'][2], 124), 'flags': 2}
    third = _line(bold, lead, variable, _span('.', variable['chars'][-1]['bbox'][2], 124))
    return [_block(first), _block(first_tail, second), _block(second_tail, third)]


class ScriptedProseBlockTests(unittest.TestCase):
    def test_two_source_line_breaks_reconnect_words_and_keep_native_anchors(self):
        source = _with_split_variables()
        saved = copy.deepcopy(source)
        joined = _join_scripted_prose_blocks(source, [])
        self.assertEqual(source, saved)
        self.assertEqual(len(joined), 1)
        self.assertEqual(len(joined[0]['lines']), 3)
        lines = [''.join(c['c'] for span in line['spans'] for c in span['chars'])
                 for line in joined[0]['lines']]
        self.assertEqual(lines[:2], ['We use xA to define the first state.',
                                    'The second state begins with yb as another value.'])
        parts = merge_inline_parts(_parts(joined[0], 1, [], paragraph=True, script_geometry=11,
                                         inline_fragments=4))
        fixed = [p for p in parts if p['fixed']]
        self.assertEqual([p['text'] for p in fixed], ['xA', 'yb', 'B', '∆x'])
        self.assertEqual([tuple(c['origin']) for p in fixed[:2] for c in p['chars']],
                         [tuple(span['chars'][0]['origin']) for span in
                          (source[0]['lines'][0]['spans'][-1], source[1]['lines'][0]['spans'][0],
                           source[1]['lines'][1]['spans'][-1], source[2]['lines'][0]['spans'][0])])

    def test_declared_nonprose_or_unverified_script_keeps_independent_blocks(self):
        for variant in ('protected', 'horizontal_gap', 'different_baseline', 'not_letter', 'unitalic'):
            with self.subTest(variant=variant):
                first, second, _ = _with_split_variables()
                script, continuation = second['lines'][0]['spans']
                protected = [{'rect': (20, 89, 180, 105)}] if variant == 'protected' else []
                if variant == 'horizontal_gap':
                    script['bbox'][0] += 3
                if variant == 'different_baseline':
                    continuation['origin'][1] += 2
                if variant == 'not_letter':
                    script['chars'][0]['c'] = '4'
                if variant == 'unitalic':
                    script['flags'] = 0
                self.assertEqual(_join_scripted_prose_blocks([first, second], protected), [first, second])

    def test_formula_keeps_rejoined_definition_apart_from_nonadjacent_prose(self):
        def body(key, page, text, rectangle, **evidence):
            return {'id': key, 'page': page, 'kind': 'body', 'text': text, 'rect': rectangle,
                    'parts': [{'fixed': False, 'size': 10, 'bold': False, 'rect': rectangle, 'text': text}],
                    **evidence}

        previous = body('previous', 1, 'We find the results by minimizing the cost function', (36, 560, 220, 620))
        definition = body('definition', 3, 'where yO is the observation vector', (36, 192, 240, 239),
                          _scripted_prose=True)
        formula = {'id': 'equation', 'page': 3, 'kind': 'formula', 'rect': (63, 155, 216, 184)}
        self.assertEqual(paragraph_groups([previous, formula, definition]), [['previous'], ['definition']])
        for negative in ([previous, definition],
                         [previous, {**formula, 'rect': (270, 155, 390, 184)}, definition],
                         [previous, formula, {**definition, '_scripted_prose': False}],
                         [{**previous, 'page': 2}, formula, definition]):
            with self.subTest(coverage=negative):
                self.assertEqual(paragraph_groups(negative), [['previous', 'definition']])
