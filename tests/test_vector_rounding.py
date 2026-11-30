"""矢量匹配回归：零面积曲线简化不能触发叠画，实际路径缺失仍要报告。"""
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import pymupdf as fitz
from paperlocale.workflow import _missing_source_vector_drawings
from paperlocale.preserved_workflow import run_preserved


class VectorRoundingTests(unittest.TestCase):
    def drawing(self, *, degenerate=False, kind='f'):
        items = [('l', fitz.Point(10, 10), fitz.Point(20, 20))]
        if degenerate:
            items.append(('c', *(fitz.Point(20, 20) for _ in range(4))))
        return {'items': items, 'type': kind, 'fill': (0, 0, 0)}

    def test_zero_area_curve_does_not_replay_existing_fill(self):
        source = self.drawing(degenerate=True)
        rewritten = self.drawing()
        self.assertEqual(_missing_source_vector_drawings(
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [source]),
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [rewritten])), [])

    def test_stroked_curve_and_missing_duplicate_are_not_hidden(self):
        source = self.drawing(degenerate=True, kind='s')
        self.assertEqual(_missing_source_vector_drawings(
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [source]),
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [self.drawing(kind='s')])), [source])
        source = self.drawing(degenerate=True)
        self.assertEqual(_missing_source_vector_drawings(
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [source, source]),
            Mock(annot_xrefs=lambda: [], get_drawings=lambda: [self.drawing()])), [source])

    def test_annotation_appearances_are_not_replayed_as_page_content(self):
        rect = fitz.Rect(30, 50, 90, 70)
        with fitz.open() as original, fitz.open() as rewritten:
            source = original.new_page()
            hidden = original.add_ocg('hidden', on=0)
            source.draw_rect((30, 100, 90, 120), oc=hidden)
            source.insert_text((30, 40), 'Body text')
            source.draw_rect(rect, fill=(1, 0, 0))
            source.draw_rect(rect, fill=(1, 0, 0))
            source.add_highlight_annot((30, 20, 90, 40))
            source = original.reload_page(source)

            candidate = rewritten.new_page()
            candidate.draw_rect(rect, fill=(1, 0, 0))
            candidate.add_highlight_annot((30, 160, 90, 180))
            self.assertEqual(len(source.get_drawings()), 3)
            self.assertEqual(len(candidate.get_drawings()), 2)
            missing = _missing_source_vector_drawings(source, candidate)
            self.assertEqual(missing, [source.get_drawings()[1]])
            self.assertEqual(len(source.annot_xrefs()), 1)
            self.assertEqual(len(candidate.annot_xrefs()), 1)

    def test_rendered_resume_can_explicitly_omit_post_render_qa(self):
        # 用户选择不运行输出后QA时，状态保持rendered，不伪造通过报告。
        manifest = {'status': 'rendered'}
        with patch('paperlocale.preserved_workflow.load_manifest', return_value=manifest), \
             patch('paperlocale.preserved_workflow._verify_source_pdf'), \
             patch('paperlocale.preserved_workflow._verify_rendered_pdf'), \
             patch('paperlocale.preserved_workflow.qa_run') as qa:
            result = run_preserved(Path('/unused'), provider=None, domain=None,
                                   plan_path=None, font_file=None, generate_qa=False)
        qa.assert_not_called()
        self.assertEqual(result['status'], 'rendered')
