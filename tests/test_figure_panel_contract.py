"""分图分组按原图注核对；测试夹具不复制论文全文或调用真实模型。"""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from paperlocale.contracts import figure_panel_groups, read_jsonl, segment_id, validate_translation, write_jsonl_atomic
from paperlocale.diagnostics import LocatedError
from paperlocale.domains import load_domain_pack
from paperlocale.pipeline import translate_segment_file
from paperlocale.providers import Segment, Translation, TranslationContext, TranslationProvider
from paperlocale.providers.base import build_prompt


# 第19篇原图注的分区句。前一句也使用 h，用于区分整组缺项和整段字母计数。
CAPTION = ('Figure 5. The (g, h) plots show anticyclone frequency. '
           'Plots apply to events in the (a, c, e, g) temperate and (b, d, f, h) Mediterranean biome.')
CORRECT = '图5。（g、h）表示反气旋频率。各子图对应（a、c、e、g）温带和（b、d、f、h）地中海生物群系的事件。'
MISSING = CORRECT.replace('b、d、f、h', 'b、d、f')
OTHER = 'The forest recovered.'


class FigurePanelContractTests(unittest.TestCase):
    def test_missing_last_panel_in_one_group(self):
        self.assertEqual(figure_panel_groups(CAPTION), [tuple('aceg'), tuple('bdfh')])
        for target in [MISSING, MISSING + '（h）', CORRECT.replace('b、d、f、h', 'b、d、f、h、i')]:
            with self.subTest(target=target):
                errors = validate_translation(CAPTION, target)
                self.assertEqual(len(errors), 1)
                self.assertTrue(errors[0].startswith('figure_panel '))
                self.assertIn('(b, d, f, h)', errors[0])

    def test_equivalent_punctuation_and_group_order_in_translation(self):
        for group in ('(b, d, f, h)', 'b/d/f/h', '（b、d、f和h）',
                      '（b）、（d）、（f）及（h）', '(b, d, f, and h)'):
            self.assertEqual(validate_translation(CAPTION, CORRECT.replace('（b、d、f、h）', group)), [])
        reordered = '图5。反气旋频率见图（g、h）。地中海和温带的分图依次为（b、d、f、h）和（a、c、e、g）。'
        self.assertEqual(validate_translation(CAPTION, reordered), [])

    def test_repeated_source_group_cannot_be_paid_for_with_earlier_occurrence(self):
        source = CAPTION.replace('Figure 5. ', 'Figure 5. Curves (b, d, f, h) show rainfall. ')
        target = MISSING.replace('图5。', '图5。曲线（b、d、f、h）表示降水。')
        self.assertTrue(any(e.startswith('figure_panel ') for e in validate_translation(source, target)))
        self.assertEqual(validate_translation(source, target.replace('（b、d、f）', '（b、d、f、h）')), [])

    def test_other_caption_and_scientific_letters(self):
        for header in ('Figure A3.', 'Fig. 9.'):
            source = header + ' Panels (b, d and f) and (a, c, and e) correspond to dry and wet conditions.'
            self.assertEqual(figure_panel_groups(source), [tuple('bdf'), tuple('ace')])
        for source in (
            CAPTION.removeprefix('Figure 5. '), CAPTION.replace('Figure 5.', 'Table 5.'),
            'Figure 2. Plots refer to coordinates (x, y, z) and coefficients (a, b, c).',
            'Figure 3. Means with different letters (a, c, e) and (b, d, f) differ significantly.',
            'Figure 4. The plot shows means with significance codes (a, c, e) and (b, d, f).',
            'Figure 7. Panels (A), (B), (C) report F and P values.',
        ):
            self.assertEqual(figure_panel_groups(source), [])

    def test_actual_prompt_and_targeted_feedback(self):
        domain = load_domain_pack('atmospheric-science')
        context = TranslationContext('en', 'zh-CN', domain)
        errors = validate_translation(CAPTION, MISSING)
        source = [Segment('caption', CAPTION), Segment('body', OTHER)]
        for ctx in (context, replace(context, repair_feedback={'caption': (MISSING, tuple(errors))})):
            prompt = build_prompt(source, ctx)
            caption, body = json.loads(prompt.rsplit('待翻译 JSON：\n', 1)[-1])
            self.assertEqual(caption['figure_panel_groups'], [list('aceg'), list('bdfh')])
            self.assertNotIn('figure_panel_groups', body)
            self.assertIn('只使用源文给出的完整占位符', prompt)
            if ctx.repair_feedback:
                self.assertEqual(caption['validation_errors'], errors)
                self.assertIn('restored_content unexpected placeholder', prompt)
        self.assertNotIn('figure_panel_groups', build_prompt([source[1]], context))


class FigurePanelPipelineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.source = base / 'segments.jsonl'
        self.cache = base / 'translations.jsonl'
        self.rows = [{'id': segment_id(text), 'source': text} for text in (OTHER, CAPTION)]
        write_jsonl_atomic(self.source, self.rows)
        self.domain = load_domain_pack('atmospheric-science')
        self.provider = Mock(spec=TranslationProvider, max_batch_segments=None, max_batch_characters=None)
        self.provider.provenance.return_value = {'provider': 'offline'}

    def run_file(self):
        return translate_segment_file(segments_path=self.source, translations_path=self.cache,
                                      provider=self.provider, domain=self.domain)

    def test_first_candidate_and_retry_must_both_pass(self):
        def translate(batch, context):
            return [Translation(s.id, MISSING if s.source == CAPTION else '森林恢复了。') for s in batch]

        self.provider.translate.side_effect = translate
        with self.assertRaises(LocatedError) as caught:
            self.run_file()
        self.assertEqual(len(self.provider.translate.call_args_list), 2)
        batch, context = self.provider.translate.call_args.args
        self.assertEqual([s.id for s in batch], [self.rows[1]['id']])
        self.assertEqual(context.repair_feedback[batch[0].id][1], tuple(caught.exception.items[0]['errors']))
        self.assertEqual([r['id'] for r in read_jsonl(self.cache)], [self.rows[0]['id']])

    def test_only_obsolete_caption_cache_is_archived_and_retranslated(self):
        good = {**self.rows[0], 'target': '森林恢复了。', 'provider': {'provider': 'historic'}}
        bad = {**self.rows[1], 'target': MISSING}
        write_jsonl_atomic(self.cache, [good, bad])
        self.provider.translate.return_value = [Translation(self.rows[1]['id'], CORRECT)]
        self.assertEqual(self.run_file(), (1, 1))
        batch = self.provider.translate.call_args.args[0]
        self.assertEqual([s.id for s in batch], [bad['id']])
        archive = read_jsonl(self.cache.with_name('quantity_cache_rejections.jsonl'))
        self.assertEqual([(r['id'], r['target']) for r in archive], [(bad['id'], MISSING)])
        self.assertTrue(archive[0]['errors'][0].startswith('figure_panel '))
        self.assertEqual(read_jsonl(self.cache)[0], good)
        self.assertEqual(self.run_file(), (2, 0))
        self.provider.translate.assert_called_once()
