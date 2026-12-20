import unittest

import pymupdf as fitz

from paperlocale.inline_vectors import remove_strokes, select_strokes, verify_strokes, write_strokes


_COMPACT_STATE = '/Type /ExtGState /OP false /op false /OPM 1 /SA false /SM .02'
_HORIZONTAL_LINE = b'q /GS gs 0 G .594 w 0 0 m 6.318 0 l S Q'


def _stroke_pdf(state=_COMPACT_STATE, commands=_HORIZONTAL_LINE):
    """生成独立内容流和原生页面资源，测试保留资源级绘制状态。"""
    with fitz.open() as document:
        page = document.new_page(width=160, height=120)
        state_ref = document.get_new_xref()
        document.update_object(state_ref, f'<< {state} >>')
        document.xref_set_key(page.xref, 'Resources', f'<< /ExtGState << /GS {state_ref} 0 R >> >>')
        contents = document.get_new_xref()
        document.update_object(contents, '<<>>')
        document.update_stream(contents, commands)
        page.set_contents(contents)
        return document.tobytes()


class InlineStrokeStateTests(unittest.TestCase):
    def test_compact_state_is_retained_on_replay(self):
        original = _stroke_pdf(commands=b'q 1 0 0 1 32 64 cm ' + _HORIZONTAL_LINE + b' Q')
        with fitz.open(stream=original, filetype='pdf') as document:
            page = document[0]
            strokes = select_strokes(page, page.get_drawings())
            self.assertEqual(strokes[0]['style']['extgstate']['fields']['SM'], ['number', '0.02'])
        cleaned, evidence = remove_strokes(original, [{'page': 1, 'strokes': strokes}])
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0]['other_content_bytes_unchanged'])
        self.assertTrue(evidence[0]['other_drawings_unchanged'])
        shift = (15.125, -12.25)
        with fitz.open(stream=cleaned, filetype='pdf') as document:
            write_strokes(document[0], strokes, shift)
            candidate = document.tobytes()
        with fitz.open(stream=candidate, filetype='pdf') as document:
            self.assertEqual(len(verify_strokes(document[0], strokes, shift)), 1)

    def test_changed_state_clipping_and_duplicates_remain_rejected(self):
        cases = (
            (_COMPACT_STATE.replace('/OP false /op false', '/OP true /op true'), _HORIZONTAL_LINE),
            (_COMPACT_STATE.replace('/SM .02', '/SM .2'), _HORIZONTAL_LINE),
            (_COMPACT_STATE + ' /CA .5', _HORIZONTAL_LINE),
            (_COMPACT_STATE, b'q 0 0 80 80 re W n ' + _HORIZONTAL_LINE + b' Q'),
            (_COMPACT_STATE, _HORIZONTAL_LINE + b'\n' + _HORIZONTAL_LINE),
        )
        for state, commands in cases:
            with self.subTest(state=state, commands=commands):
                with fitz.open(stream=_stroke_pdf(state, commands), filetype='pdf') as document:
                    page = document[0]
                    self.assertTrue(page.get_drawings())
                    with self.assertRaisesRegex(ValueError, 'unsupported, duplicated or ambiguous'):
                        select_strokes(page, page.get_drawings())
