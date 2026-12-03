"""上下标横坐标重合、但分别写在不同原生行中的复合变量须作为整体移动。"""
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from paperlocale.paragraph_layout import bind_inline_glyphs, fit_paragraph
from paperlocale.source_layout import extract_layout, load_plan, save_json, units_from_plan


def write_fixture(path, lower_offset, *, compound=False, qualifier_labels=None):
    """在一个 PDF 文本对象内写入两组上下标和相邻常规正文（坐标单位 pt）。"""
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.insert_font(fontname='tiro')
        page.insert_font(fontname='helv')
        commands = ['BT']
        def draw(x, y, text, size, font='tiro'):
            commands.append(f'/{font} {size} Tf 1 0 0 1 {x} {page.rect.height-y} Tm <{text.encode().hex()}> Tj')
            return x + fitz.get_text_length(text, fontsize=size, fontname=font)

        if qualifier_labels:
            x = draw(40, 80, 'We compared Tr', 10)
            for (upper, lower), tail in zip(qualifier_labels, ('and Tr', 'in spring.')):
                right = draw(x, 76.4, upper, 7)
                bottom = draw(x, 80+lower_offset, lower, 7)
                x = draw(max(right, bottom)+2.2, 80, tail, 10)
            draw(40, 122, 'We compared v, fut across sites.', 10)
        elif compound:
            x = draw(40, 80, 'We compared LMF', 10)
            for variable in ('Ta', 'SM'):
                right = draw(x, 76.4, 't', 7)
                right = draw(right, 76.4, '-', 7, 'helv')
                right = draw(right, 76.4, variable, 7)
                if variable == 'Ta':
                    bottom = draw(x, 80+lower_offset, 'Tot', 7)
                else:
                    bottom = draw(x, 80+lower_offset, 'pre', 7)
                    bottom = draw(bottom, 80+lower_offset, '-', 7, 'helv')
                    bottom = draw(bottom, 80+lower_offset, 'Tr', 7)
                x = draw(max(right, bottom)+2.2, 80, 'and LMF' if variable=='Ta' else 'between sites.', 10)
        else:
            x = draw(40, 80, 'We compared (RR', 10)
            for year in ['Y18', 'Y19']:
                right = draw(x, 76.4, year, 7.5)
                last = draw(x, 80+lower_offset, 'delta', 7.5)
                x = draw(max(right, last)+1, 80, ', RR' if year=='Y18' else ') between sites.', 10)
        draw(40, 94, 'The next observation was independent.', 10)
        if compound:
            # 连续小字也可能只有下标。普通字号的连字符词应与之区别。
            x = draw(40, 108, 'This function f', 10)
            x = draw(x, 110.3, 't', 7)
            x = draw(x, 110.3, '-', 7, 'helv')
            x = draw(x, 110.3, 'Ta', 7)
            draw(x+2.2, 108, 'uses the dry-hot sample.', 10)
        commands.append('ET')
        stream = doc.get_new_xref()
        doc.update_object(stream, '<<>>')
        doc.update_stream(stream, '\n'.join(commands).encode())
        page.set_contents(stream)
        doc.save(path)


class StackedInlineScriptTests(unittest.TestCase):
    def test_rejoins_base_and_both_scripts_without_freezing_prose(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'stacked.pdf'
            write_fixture(path, 2.7)
            old = extract_layout(path, paragraph=True, native_inline_math=3)
            checkpoint = Path(tmp)/'old-plan.json'
            save_json(checkpoint, old)
            _, old_units = load_plan(path, checkpoint, paragraph=True)
            self.assertTrue(any(u['source'].startswith('delta') for u in old_units))
            plan = extract_layout(path, paragraph=True)
            units = units_from_plan(plan, paragraph=True)
            unit = next(u for u in units if 'We compared' in u['source'])
            self.assertEqual(plan['native_inline_math_revision'], 6)
            self.assertIn('We compared {v0}, {v1} between sites.', unit['source'])
            self.assertTrue(any('The next observation' in u['source'] for u in units))
            bind_inline_glyphs(path, [unit])
            placed = fit_paragraph(unit, '我们比较了各站点的{v0}和{v1}。', fitz.Font('china-s'), None, None)
            self.assertIsNotNone(placed)
            for index, year in enumerate(['Y18', 'Y19']):
                anchor = unit['anchors'][index]
                self.assertEqual(anchor['text'].strip('()'), 'RR'+year+'delta')
                self.assertEqual(sum(p.get('inline_anchor') is anchor for p in placed), 1)
                # 核对参与重放的源字形原点。相同 x 上有高、低两个 y，均与基字不同。
                glyphs = [g for g in anchor['glyphs'] if g['text'] in ('R','Y','d')]
                base, top, bottom = (next(g for g in glyphs if g['text']==c)['origin'] for c in ('R','Y','d'))
                self.assertAlmostEqual(top[0], bottom[0], places=2)
                self.assertLess(top[1], base[1])
                self.assertGreater(bottom[1], base[1])

    def test_multifont_exponents_keep_the_lower_label_and_leave_the_conjunction_translatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'compound.pdf'
            write_fixture(path, 2.3, compound=True)
            # v4 曾用最后的小字号片段作完整上标。旧计划仍应依原约定重算。
            old = extract_layout(path, paragraph=True, script_geometry=4)
            checkpoint = Path(tmp)/'previous.json'
            save_json(checkpoint, old)
            restored, _ = load_plan(path, checkpoint, paragraph=True)
            self.assertEqual(old, restored)
            current = extract_layout(path, paragraph=True)
            unit = next(u for u in units_from_plan(current, paragraph=True) if 'We compared' in u['source'])
            self.assertEqual(current['script_geometry_revision'], 11)
            self.assertIn('We compared {v0} and {v1} between sites.', unit['source'])
            self.assertEqual([a['text'] for a in unit['anchors'][:2]], ['LMFt-TaTot', 'LMFt-SMpre-Tr'])
            units = units_from_plan(current, paragraph=True)
            function = next(u for u in units if 'This function' in u['source'])
            self.assertIn('uses the dry-hot sample.', function['source'])
            self.assertIn('ft-Ta', [a['text'] for a in function['anchors']])
            bind_inline_glyphs(path, [unit])
            for anchor in unit['anchors'][:2]:
                base, top, bottom = [anchor['glyphs'][i]['origin'] for i in (0, 3, 7)]
                self.assertAlmostEqual(top[0], bottom[0], places=2)
                self.assertLess(top[1], base[1])
                self.assertGreater(bottom[1], base[1])

    def test_comma_separated_upper_labels_keep_both_scripts_and_release_adjacent_prose(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'periods.pdf'
            write_fixture(path, 2.7, qualifier_labels=(('v, his', 'k'), ('v, fut', 'k-1')))
            old = extract_layout(path, paragraph=True, script_geometry=6)
            checkpoint = Path(tmp)/'previous.json'
            save_json(checkpoint, old)
            restored, old_units = load_plan(path, checkpoint, paragraph=True)
            self.assertEqual(old, restored)
            self.assertFalse(any(a['text']=='Trv, futk-1' for u in old_units for a in u['anchors']))
            units = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)
            unit = next(u for u in units if 'in spring.' in u['source'])
            self.assertIn('We compared {v0} and {v1} in spring.', unit['source'])
            self.assertEqual([a['text'] for a in unit['anchors']], ['Trv, hisk', 'Trv, futk-1'])
            self.assertTrue(any('We compared v, fut across sites.' in u['source'] for u in units))
            bind_inline_glyphs(path, [unit])
            for anchor in unit['anchors']:
                base, top = [g['origin'] for g in anchor['glyphs'][:3:2]]
                bottom = next(g['origin'] for g in anchor['glyphs'] if g['text']=='k')
                self.assertAlmostEqual(top[0], bottom[0], places=2)
                self.assertLess(top[1], base[1])
                self.assertGreater(bottom[1], base[1])

    def test_comma_outside_the_upper_label_does_not_join_the_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'punctuation.pdf'
            write_fixture(path, 2.7, qualifier_labels=(('v,', 'k'), ('v, fut', 'k,m')))
            units = units_from_plan(extract_layout(path, paragraph=True), paragraph=True)
            anchors = [a['text'] for u in units for a in u['anchors']]
            self.assertNotIn('Trv,k', anchors)
            self.assertNotIn('Trv, futk,m', anchors)

    def test_lower_word_on_different_line_is_not_a_second_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'separate.pdf'
            write_fixture(path, 16)
            plan = extract_layout(path, paragraph=True)
            self.assertFalse(any('Y18delta' in a['text'] or 'Y19delta' in a['text']
                                 for unit in units_from_plan(plan, paragraph=True) for a in unit['anchors']))
