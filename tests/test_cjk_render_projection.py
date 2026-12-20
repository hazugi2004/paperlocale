import unittest

from paperlocale.preserved_workflow import _render_model_target


class CJKRenderProjectionTests(unittest.TestCase):
    def test_cjk_punctuation_does_not_need_zero_width_breaks(self):
        source = '“\u200b\u200b叶片\u200b”\u200b、\u200b枝条'
        self.assertEqual(_render_model_target(source), '“叶片”、枝条')
        self.assertIn('\u200b\u200b', source)

    def test_keeps_non_cjk_boundaries_and_other_format_characters(self):
        source = 'ไทย\u200bภาษา，A\u200b“叶”\u200b{v0}，两\u200c个'
        self.assertEqual(_render_model_target(source), source)
