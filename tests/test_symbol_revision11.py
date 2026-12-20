"""用合成 CFF 验证已校对的行内数学符号与旧修订隔离。"""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

from paperlocale.source_symbols import (
    _REVIEWED_DELTA_OUTLINES, _REVIEWED_INLINE_MATH_OUTLINES, restore_verified_symbols,
)
from test_corpus_encoding import fixture
from test_symbol_revision6 import _decimal_fixture, _identity


class InlineMathSymbolTests(unittest.TestCase):
    def test_known_outline_requires_source_code_and_same_baseline_context(self):
        cases = [
            ('\x01', '⋅', '(', ')', '[', ')'),
            (';', '∼', ' ', '5', ' ', 'x'),
        ]
        for code, symbol, left, right, other_left, other_right in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'symbols.pdf'
                fixture(path, control_code=ord(code))
                with pymupdf.open(path) as document:
                    page = document[0]
                    span = page.get_text('rawdict')['blocks'][0]['lines'][0]['spans'][0]
                    native, = span['chars']
                    self.assertEqual(native['c'], code)
                    _, _, digest = _identity(page, native)

                    def recover(before, after, delta_y=0, *, current=True):
                        # 邻字只用来控制上下文，中心字符仍由实际嵌入字体绑定。
                        x, y = native['origin']
                        candidate = deepcopy(native)
                        characters = [
                            {'c': before, 'origin': (x - 4, y)},
                            candidate,
                            {'c': after, 'origin': (x + 10, y + delta_y)},
                        ]
                        line = {'dir': (1, 0), 'spans': [{**span, 'chars': characters}]}
                        restore_verified_symbols(page, [{'lines': [line]}], shared_cache,
                                                 reviewed_inline_math=current)
                        return candidate

                    shared_cache = {}
                    self.assertEqual(recover(left, right), native)
                    with patch.dict(_REVIEWED_INLINE_MATH_OUTLINES, {(code, digest): symbol}):
                        shared_cache.clear()
                        self.assertEqual(recover(left, right, current=False), native)
                        self.assertEqual(recover(left, right), {**native, 'c': symbol, 'native_text': code})
                        self.assertEqual(recover(other_left, other_right), native)
                        self.assertEqual(recover(left, right, delta_y=1), native)
                        self.assertEqual(recover(left, right, current=False), native)

    def test_type1_delta_requires_reviewed_outline_and_keeps_native_digit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'delta.pdf'
            _decimal_fixture(path, kind='pfa')
            with pymupdf.open(path) as document:
                ref = document[0].get_fonts()[0][0]
                cmap = int(document.xref_get_key(ref, 'ToUnicode')[1].split()[0])
                document.update_stream(cmap, document.xref_stream(cmap).replace(b'003A', b'0031'))
                source = document.tobytes()

            with pymupdf.open(stream=source, filetype='pdf') as document:
                page = document[0]
                blocks = page.get_text('rawdict')['blocks']
                span = next(span for block in blocks for line in block['lines'] for span in line['spans']
                            if any(char['c'] == '1' for char in span['chars']))
                native = next(char for char in span['chars'] if char['c'] == '1')
                identity = _identity(page, native)
                shared_cache = {}

                def recover(font, *, current=True):
                    candidate = deepcopy(native)
                    line = {'dir': (1, 0), 'spans': [{**span, 'font': font, 'chars': [candidate]}]}
                    restore_verified_symbols(page, [{'lines': [line]}], shared_cache,
                                             reviewed_inline_math=current)
                    return candidate

                self.assertEqual(recover('MTMI'), native)
                shared_cache.clear()
                with patch.dict(_REVIEWED_DELTA_OUTLINES, {identity: 'Δ'}):
                    self.assertEqual(recover('MTMI', current=False), native)
                    self.assertEqual(recover('MTMI'), {**native, 'c': 'Δ', 'native_text': '1'})
                    self.assertEqual(recover('FixturePFA'), native)
                    self.assertEqual(recover('MTMI', current=False), native)
