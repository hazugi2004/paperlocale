"""配对撇号与时段下标时，源字号、水平回退和两条基线是必要证据。"""
from pathlib import Path
import tempfile
import unittest

import pymupdf as fitz

from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


def specimen(path, *, label='90d', lower_offset=3, x_offset=0, upper='′'):
    with fitz.open() as doc:
        page = doc.new_page()
        # 内嵌 MuPDF 自带的完整字体，保留 U+2032 的真实映射。Base14 的
        # 单字节插入会把该字符画成中点，无法测得这里的重叠原字形条件。
        page.insert_font(fontname='FullItalic', fontbuffer=fitz.Font('tiit').buffer)
        page.insert_text((40, 80), 'Results show ', fontname='tiro', fontsize=10)
        x = 40 + fitz.get_text_length('Results show ', fontname='tiro', fontsize=10)
        page.insert_text((x, 80), 'P', fontname='tiit', fontsize=10)
        x += fitz.get_text_length('P', fontname='tiit', fontsize=10)
        page.insert_text((x, 76.6), upper, fontname='FullItalic', fontsize=7.5)
        page.insert_text((x + x_offset, 80 + lower_offset), label, fontname='tiro', fontsize=7.5)
        x += x_offset + fitz.get_text_length(label, fontname='tiro', fontsize=7.5)
        page.insert_text((x+3, 80), 'and the 90 d mean.', fontname='tiro', fontsize=10)
        doc.save(path)


def relative_specimen(path, *, upper='rel', mark='′', lower='90 d', lower_dx=0, prime_dy=0):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_font(fontname='Prime', fontbuffer=fitz.Font('tiit').buffer)
        prose = 'We describe the history of normalized values and not of '
        page.insert_text((40, 80), prose, fontname='tiro', fontsize=10)
        x = 40 + fitz.get_text_length(prose, fontname='tiro', fontsize=10)
        page.insert_text((x, 80), 'f', fontname='tiit', fontsize=10)
        # 撇号接基字；rel 和 90 d 的左缘相同，均比撇号偏右。与原件
        # 一致，上标文字和撇号使用不同字体，原生提取会给出两个 span。
        prime_x = x + fitz.get_text_length('f', fontname='tiit', fontsize=10) + 1.7
        page.insert_text((prime_x, 76.4 + prime_dy), mark, fontname='Prime', fontsize=7.6)
        label_x = prime_x + fitz.Font('tiit').text_length(mark, fontsize=7.6) + .5
        page.insert_text((label_x, 75.25), upper, fontname='tiro', fontsize=7.6)
        page.insert_text((label_x + lower_dx, 82.7), lower, fontname='tiro', fontsize=7.6)
        right = label_x + max(fitz.get_text_length(upper, fontname='tiro', fontsize=7.6),
                              lower_dx + fitz.get_text_length(lower, fontname='tiro', fontsize=7.6))
        page.insert_text((right + .5, 80), '(C)', fontname='tiit', fontsize=10)
        page.insert_text((right + 17, 80), ' as in Section 3.', fontname='tiro', fontsize=10)
        doc.save(path)


class PrimedDurationTests(unittest.TestCase):
    def test_relative_label_and_duration_preserve_the_contrast_with_a_complete_anchor(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'relative.pdf'
            relative_specimen(path)
            old = extract_layout(path, paragraph=True, script_geometry=8)
            saved = Path(folder) / 'old-plan.json'
            save_json(saved, old)
            self.assertEqual(load_plan(path, saved, paragraph=True)[0], old)
            current = extract_layout(path, paragraph=True)
            units = units_from_plan(current, paragraph=True)
            unit = next(u for u in units if 'normalized values' in u['source'])
            self.assertRegex(unit['source'], r'and not of\s*\{v0\} as in Section 3')
            chars = [c for c in unit['anchors'][0]['chars'] if c['text'].strip()]
            self.assertEqual(''.join(c['text'] for c in chars), 'f′rel90d(C)')
            by_letter = {c['text']: c for c in chars}
            self.assertAlmostEqual(by_letter['r']['origin'][0], by_letter['9']['origin'][0], places=3)
            self.assertTrue(by_letter['r']['origin'][1] < by_letter['f']['origin'][1] < by_letter['9']['origin'][1])
            self.assertNotEqual(old['blocks'], current['blocks'])

    def test_relative_duration_requires_a_true_prime_adjacent_label_and_aligned_time(self):
        for kwargs in ({'upper': 'wet'}, {'mark': '’'}, {'lower': 'and'}, {'lower_dx': 5},
                       {'prime_dy': 3}):
            with self.subTest(case=kwargs), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'not-relative.pdf'
                relative_specimen(path, **kwargs)
                old = extract_layout(path, paragraph=True, script_geometry=8)
                new = extract_layout(path, paragraph=True)
                self.assertEqual(old['blocks'], new['blocks'])

    def test_primed_variable_keeps_full_native_duration_but_body_duration_is_translatable(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'prime.pdf'
            specimen(path)
            old = extract_layout(path, paragraph=True, script_geometry=7)
            saved = Path(folder) / 'plan.json'
            save_json(saved, old)
            self.assertEqual(load_plan(path, saved, paragraph=True)[0], old)
            current = extract_layout(path, paragraph=True)
            units = units_from_plan(current, paragraph=True)
            unit = next(u for u in units if 'Results' in u['source'])
            value = next(a for a in unit['anchors'] if a['text'].replace(' ', '') == 'P′90d')
            self.assertIn('and the 90 d mean.', unit['source'])
            letters = [c for c in value['chars'] if c['text'].strip()]
            self.assertEqual([c['text'] for c in letters], list('P′90d'))
            self.assertAlmostEqual(letters[2]['origin'][0], letters[1]['origin'][0], places=2)
            self.assertTrue(letters[1]['origin'][1] < letters[0]['origin'][1] < letters[2]['origin'][1])
            self.assertNotEqual(old['blocks'], current['blocks'])

    def test_ordinary_prime_other_labels_and_displaced_scripts_keep_saved_behavior(self):
        for kwargs in ({'lower_offset': 0}, {'x_offset': 12}, {'upper': '’'}, {'label': 'and'}):
            with self.subTest(case=kwargs), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'not-an-attached-duration.pdf'
                specimen(path, **kwargs)
                old = extract_layout(path, paragraph=True, script_geometry=7)
                new = extract_layout(path, paragraph=True)
                self.assertEqual(new['blocks'], old['blocks'])
