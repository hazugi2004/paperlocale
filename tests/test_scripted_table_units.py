import copy
import unittest

import pymupdf as fitz

from paperlocale.source_layout import _join_split_table_units, units_from_plan


def part(value, x, baseline, size=10, width=5, fixed=False):
    chars = [{'text': c, 'origin': [x+i*width, baseline],
              'rect': [x+i*width, baseline-size, x+(i+1)*width, baseline+size/4]}
             for i,c in enumerate(value)]
    return {'text': value, 'rect': [x, baseline-size, x+len(chars)*width, baseline+size/4],
            'chars': chars, 'page': 1, 'fixed': fixed, 'bold': False, 'size': size, 'baseline': baseline}


def block(sid, parts, kind='caption'):
    box = fitz.Rect(parts[0]['rect'])
    for item in parts[1:]:
        box |= fitz.Rect(item['rect'])
    return {'id': sid, 'kind': kind, 'page': 1, 'rect': list(box), 'parts': parts,
            'text': ''.join(p['text'] for p in parts)}


def sample(*, elevation=4, separation=0):
    title = part('Table 2. Net radiation (W m', 39, 70)
    x = title['rect'][2]+separation
    exponent = part('−2', x, 70-elevation, size=6, width=3, fixed=True)
    parenthesis = part(')', exponent['rect'][2], 70, fixed=True)
    exponent['text'] += ')'
    exponent['chars'].extend(parenthesis['chars'])
    exponent['rect'] = list(fitz.Rect(exponent['rect']) | fitz.Rect(parenthesis['rect']))
    description = part('. Means for summer.', parenthesis['rect'][2], 70)
    continuation = part('All periods use monthly means.', 50, 82)
    return [block('right', [exponent, description, continuation]), block('left', [title])], [
        {'page': 1, 'kind': 'table', 'rect': [38, 87, 300, 490]}]


class ScriptedTableUnitTests(unittest.TestCase):
    def test_preserve_unit_geometry_with_right_block_sorted_first(self):
        blocks, table = sample()
        before = copy.deepcopy(blocks)
        protection = copy.deepcopy(table)
        [joined] = _join_split_table_units(blocks, table)
        self.assertEqual(table, protection)
        self.assertEqual(joined['text'], 'Table 2. Net radiation (W m−2). Means for summer.All periods use monthly means.')
        self.assertEqual([c for p in joined['parts'] for c in p['chars']], [
            c for b in reversed(before) for p in b['parts'] for c in p['chars']])
        [unit] = units_from_plan({'blocks':[joined], 'groups': [[joined['id']]], 'protected_regions': table}, paragraph=True)
        self.assertEqual(unit['source'], 'Table 2. Net radiation {v0}. Means for summer. All periods use monthly means.')
        self.assertEqual(len(unit['frames']), 1)
        [anchor] = unit['anchors']
        self.assertEqual(anchor['text'], '(W m−2)')
        self.assertEqual([c['origin'][1] for c in anchor['chars']], [70,70,70,70,66,66,70])

    def test_omit_ambiguous_or_unproven_pairs(self):
        misplaced, table = sample(separation=8)
        no_script, _ = sample(elevation=0)
        no_table, _ = sample()
        list_label, _ = sample()
        list_label[1]['text'] = 'Figure 2. Net radiation (W m'
        independent_math, _ = sample()
        independent_math[0]['kind'] = 'formula'
        crossing, _ = sample()
        crossing.append(block('body', [part('Neighbor', 63, 80)], 'body'))
        double_table, _ = sample()
        table_in_caption, _ = sample()
        for blocks, protected in ((misplaced, table), (no_script, table), (no_table, []),
                                  (list_label, table), (independent_math, table), (crossing, table),
                                  (double_table, table*2), (table_in_caption, [{**table[0], 'rect':[38, 84, 300, 490]}])):
            with self.subTest(blocks=[b['id'] for b in blocks], table=protected):
                before = copy.deepcopy(blocks)
                self.assertEqual(_join_split_table_units(blocks, protected), before)
