"""数学字体的索引可在另一原生行回到上标的起点，左右仍有正常字号的正文。"""
import copy
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.source_layout import _join_stacked_scripts, extract_layout, load_plan, save_json, units_from_plan
from test_enclosed_script_fragments import _span


def script_pair(base='NDVI', upper='min', lower='J,n', *, prime=True):
    spans = [_span('We measured '+base, 10)]
    x = spans[-1]['chars'][-1]['bbox'][2]
    if prime:
        spans.append(_span('′', x, 96.5, 7.5))
        x += 3
    if upper:
        spans.append(_span(upper, x, 95.6, 7.5))
    else:
        x -= 3
    bottom = _span(lower, x, 102.7, 7.5)
    bottom['flags'] = 2
    tail = _span(' in summer.', x + 22)
    return {'dir': (1, 0), 'spans': spans}, {'dir': (1, 0), 'spans': [bottom, tail]}


def join(pair, revision):
    return _join_stacked_scripts(*pair, compound=True, qualified_upper=True,
                                 primed_duration=True, relative_duration=True, indexed_labels=revision >= 11)


class IndexedStackedScriptsTests(unittest.TestCase):
    def test_prime_with_single_or_multiple_indices_collects_only_the_printed_variable(self):
        for name, upper, lower, prime in [('NDVI', 'min', 'J', True),
                ('NDVI', '', 'j,t,n', True), ('A', 'ev', 'J,n', False)]:
            with self.subTest(variable=(name, upper, lower)):
                pair = script_pair(name, upper, lower, prime=prime)
                self.assertFalse(join(copy.deepcopy(pair), 10))
                self.assertTrue(join(pair, 11))
                chars = [c for line in pair for s in line['spans'] for c in s['chars']]
                self.assertEqual(''.join(c['c'] for c in chars if c.get('_stack_script')),
                                 name + ('′' if prime else '') + upper + lower)
                self.assertEqual(''.join(c['c'] for c in chars if not c.get('_stack_script')),
                                 'We measured  in summer.')

    def test_prose_punctuation_wrong_script_size_or_horizontal_position_are_not_indices(self):
        for case in ('J,n,', 'and', 'J, n, results', 'far', 'regular', 'same_baseline', 'fraction'):
            with self.subTest(case=case):
                pair = script_pair(lower=case if case in ('J,n,', 'and', 'J, n, results') else 'J,n')
                bottom = pair[1]['spans'][0]
                if case == 'far':
                    for c in bottom['chars']:
                        c['origin'][0] += 8
                elif case == 'regular':
                    bottom['size'] = 10
                elif case == 'same_baseline':
                    bottom['chars'][0]['origin'][1] = 100
                elif case == 'fraction':
                    bottom['chars'][0]['_filled_fraction'] = True
                self.assertFalse(join(pair, 11))

    def test_two_printed_rows_with_an_index_reload_using_the_saved_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'indices.pdf'
            with fitz.open() as doc:
                pg = doc.new_page(width=300, height=300)
                pg.insert_text((35, 90), 'We used A', fontsize=10, fontname='tiro')
                x = 35 + fitz.get_text_length('We used A', fontsize=10, fontname='tiro')
                pg.insert_text((x, 86), 'ev', fontsize=7, fontname='tiro')
                pg.insert_text((x, 93), 'J,n', fontsize=7, fontname='tiit')
                pg.insert_text((x+15, 90), 'in summer.', fontsize=10, fontname='tiro')
                doc.save(path)
            plan = extract_layout(path, paragraph=True, script_geometry=10)
            saved = Path(tmp)/'checkpoint.json'
            save_json(saved, plan)
            checked, old_units = load_plan(path, saved, paragraph=True)
            self.assertEqual(plan, checked)
            # 此 PDF 的两个基线已在同一个原生块内，旧引擎原有同行规则亦可合并。
            # 上面 raw 用例单独验证回到下一原生块的分支；这里保留原来正确的公式。
            self.assertTrue(any('AevJ,n' in a['text'] for u in old_units for a in u['anchors']))
            current = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)
            unit = next(u for u in current if 'We used' in u['source'])
            self.assertEqual([a['text'] for a in unit['anchors']], ['AevJ,n'])
            self.assertIn('in summer.', unit['source'])
