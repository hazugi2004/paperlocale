"""可打印间距重音只在原字形确实盖在拉丁字母上时合成。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf as fitz

from paperlocale.paragraph_layout import bind_inline_glyphs, verify_inline, write_inline
from paperlocale.source_layout import _parts, extract_layout, load_plan, save_json
from paperlocale.source_symbols import REVIEWED_SPACING_ACCENTS, restore_verified_symbols
from test_symbol_revision6 import _identity
from test_symbol_revision8 import overlay_fixture


def _chars(raw):
    return [c for b in raw for line in b.get('lines', []) for span in line['spans'] for c in span['chars']]


class SpacingAccentTests(unittest.TestCase):
    def test_nfc_search_original_glyphs_and_standalone_spacing_marks(self):
        for mark, base, combining, accented in [('˘', 'g', '\u0306', 'ğ'), ('´', 'c', '\u0301', 'ć')]:
            with self.subTest(mark=mark), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / 'overlay.pdf'
                overlay_fixture(source, spacing=mark, letter=base)
                with fitz.open(source) as doc:
                    page = doc[0]
                    raw = page.get_text('rawdict')['blocks']
                    marks = [c for c in _chars(raw) if c['c'] == mark]
                    self.assertEqual(len(marks), 2)
                    key = (*_identity(page, marks[0]), mark)
                    restore_verified_symbols(page, raw, {}, reviewed_spacing_accents=True)
                    self.assertFalse(any('native_prefix' in c for c in _chars(raw)))

                # 用自造轮廓替代经核验的出版社轮廓，验证从输入 PDF 到落盘的整条链。
                with patch.dict(REVIEWED_SPACING_ACCENTS, {key: combining}):
                    with fitz.open(source) as doc:
                        page = doc[0]
                        raw, cache = page.get_text('rawdict')['blocks'], {}
                        restore_verified_symbols(page, raw, cache, reviewed_spacing_accents=True)
                        chars = _chars(raw)
                        self.assertEqual([c['c'] for c in chars if 'native_prefix' in c], [accented])
                        self.assertEqual([c['origin'] for c in chars if c['c'] == mark], [marks[1]['origin']])
                        old = page.get_text('rawdict')['blocks']
                        restore_verified_symbols(page, old, cache)
                        self.assertEqual([c['origin'] for c in _chars(old) if c['c'] == mark],
                                         [m['origin'] for m in marks])
                        parts = [p for block in raw for p in _parts(block, 1, [], paragraph=True)]
                    for revision in (9, 10):
                        plan = extract_layout(source, paragraph=True, symbol_revision=revision)
                        path = Path(directory) / f'plan-{revision}.json'
                        save_json(path, plan)
                        self.assertEqual(load_plan(source, path, paragraph=True)[0], plan)

                anchor = next(p for p in parts if p['text'] == 'Kuli' + accented)
                bind_inline_glyphs(source, [{'anchors': [anchor], 'slots': [[], []]}])
                glyph, letter = anchor['glyphs'][-2:]
                self.assertEqual((glyph['glyph_id'], glyph['combining_text'], glyph['origin']),
                                 (1, combining, marks[0]['origin']))
                self.assertEqual((letter['glyph_id'], letter['text']), (2, accented))
                placed = {'page': 1, 'inline_anchor': anchor, 'shift': [20, 30]}
                output = Path(directory) / 'replay.pdf'
                with fitz.open(source) as doc:
                    doc.xref_set_key(doc[0].xref, 'Contents', 'null')
                    write_inline(doc[0], placed, {})
                    doc.save(output)
                self.assertEqual(verify_inline(output, [placed])[0]['glyphs'], 6)
                with fitz.open(output) as doc:
                    self.assertEqual(doc[0].get_text().strip(), 'Kuli' + accented)
                    self.assertTrue(doc[0].search_for('Kuli' + accented))
                    native = [(c[0], c[1]) for span in doc[0].get_texttrace() for c in span['chars']]
                    self.assertIn((ord(combining), 1), native)
                    self.assertIn((ord(accented), 2), native)
