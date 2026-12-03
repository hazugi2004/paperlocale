"""用期刊实际墨迹、字号和基线单测带时段下标的函数上横线。"""
import copy
import unittest

import pymupdf as fitz

from paperlocale.source_layout import _short_overbar


class ScriptedFunctionOverbarTests(unittest.TestCase):
    def setUp(self):
        self.base = 9.9626
        self.small = 7.5716
        owner = {'kind': 'body', 'parts': [
            {'fixed': False, 'text': 'climatologically high', 'baseline': 581.415,
             'rect': [48,573,125,584]}]}
        fixed = {'fixed': True, 'size': self.base}
        script = {'fixed': True, 'size': self.small}
        ordinary = {'fixed': False, 'size': self.small}
        # 来源是原第11页 f_{90 d}(C)。d 被单列为可译普通字符，其物理
        # 字号、基线与 90 一致。横线覆盖全式，不含随后图号前的圆括号。
        geometry = [
            ('f', fixed, 127.068,581.415, (127.785,574.660,133.474,583.477), self.base),
            ('9', script,132.408,582.909, (132.635,577.790,135.883,583.075), self.small),
            ('0', script,136.194,582.909, (136.376,577.790,139.798,583.015), self.small),
            ('d', ordinary,141.221,582.909, (141.426,577.737,144.939,582.984), self.small),
            ('(', fixed,145.509,581.415, (146.386,574.680,148.936,583.178), self.base),
            ('C', fixed,149.225,581.415, (149.843,574.780,156.050,581.594), self.base),
            (')', fixed,156.697,581.415, (156.976,574.680,159.526,583.178), self.base),
        ]
        self.entries = [(owner, part, {'text': ch, 'origin': [x,y]}, fitz.Rect(ink), size)
                        for ch, part, x, y, ink, size in geometry]
        self.rule = {'rect': [127.068,572.966,160.413,572.966], 'width': .458}

    def test_only_the_complete_scripted_function_moves(self):
        owner, part = self.entries[0][:2]
        comma = (owner,part,{'text': ',', 'origin': [162,581.415]},fitz.Rect(162,579,164,583),self.base)
        entries = [*self.entries, comma]
        selected, _, label = _short_overbar(entries, self.rule, scripted_functions=True)
        self.assertEqual(selected, self.entries)
        self.assertEqual(label, r'\overline{f_{90d}(C)}')
        self.assertIsNone(_short_overbar(entries, self.rule))

    def test_requires_a_lowered_smaller_script_and_math_argument(self):
        for index,size,y,fixed in [(3,self.base,581.415,False), (3,self.small,581.415,False),
                                   (5,self.base,581.415,False), (6,self.small,582.909,True)]:
            with self.subTest(index=index, size=size, baseline=y):
                entries = copy.deepcopy(self.entries)
                b,p,c,ink,_ = entries[index]
                entries[index] = b,{**p,'fixed':fixed},{**c,'origin':[c['origin'][0],y]},ink,size
                self.assertIsNone(_short_overbar(entries, self.rule, scripted_functions=True))

    def test_rejects_fraction_rule_and_wider_table_line(self):
        # 与横线同心且紧邻上方的完整分子否决上横线。宽表线也不能仅因
        # 其下方有数学词元便被收走。
        own = {'kind':'formula'}
        numerator = (own,{'fixed':True,'size':self.base},{'text':'N','origin':[141,571]},
                     fitz.Rect(141,562,146.481,571),self.base)
        self.assertIsNone(_short_overbar([numerator,*self.entries], self.rule, scripted_functions=True))
        offset = (own, {'fixed': True, 'size': self.small}, {'text': 'N', 'origin': [133,571]},
                  fitz.Rect(133,564,138,571), self.small)
        self.assertIsNone(_short_overbar([offset,*self.entries], self.rule, scripted_functions=True))
        self.assertIsNone(_short_overbar(self.entries, {**self.rule,'rect':[120,572.966,167,572.966]},
                                         scripted_functions=True))

    def test_display_equation_keeps_its_component_overbars_in_place(self):
        for owner in ({'kind': 'formula', 'parts': self.entries[0][0]['parts']},
                      {'kind': 'body', 'parts': []}):
            with self.subTest(owner=owner):
                entries = [(owner, *entry[1:]) for entry in self.entries]
                self.assertIsNone(_short_overbar(entries, self.rule, scripted_functions=True))

