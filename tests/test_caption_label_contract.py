import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from paperlocale.caption_labels import confirmed_caption_ids, project_cached_caption
from paperlocale.contracts import protected_counts, segment_id, validate_translation, write_jsonl_atomic
from paperlocale.diagnostics import LocatedError
from paperlocale.domains import load_domain_pack
from paperlocale.pipeline import translate_segment_file
from paperlocale.providers import Segment, Translation, TranslationContext, TranslationProvider
from paperlocale.providers.base import _keyed_request
from paperlocale.providers.qwen_mt import QwenMTProvider


class CaptionLabelContractTests(unittest.TestCase):
    def test_requires_all_label_fields_and_keeps_scientific_body(self):
        source = 'TABLE IV. TABLE and WS represent two inputs at 4 mm.'
        target = '表IV. TABLE和WS是4毫米处的两个输入。'
        self.assertEqual(validate_translation(source, target, caption=True), [])
        self.assertEqual(protected_counts(source, caption=True)['abbreviation'], {'TABLE': 1, 'WS': 1})
        for wrong in ('图IV.', '表V.', '补充表IV.', '表IV. TABLE IV.', 'TABLE IV.', '表 TABLE IV.',
                      '表IV（TABLE IV）.', '表IV. 表IV.'):
            with self.subTest(wrong=wrong):
                revised = target.replace('表IV.', wrong, 1)
                self.assertTrue(any(e.startswith('caption_label ') for e in
                                    validate_translation(source, revised, caption=True)))
        self.assertTrue(any(e.startswith('abbreviation ') for e in
                            validate_translation(source, target.replace('TABLE', ''), caption=True)))
        self.assertTrue(any(e.startswith('quantity ') for e in
                            validate_translation(source, target.replace('4毫米', ''), caption=True)))
        # 同一英文起始词在正文中仍按既有合约保护，不能凭文字猜成版面标签。
        self.assertFalse(validate_translation('TABLE 1 provides the flux.', 'TABLE 1给出通量。'))
        self.assertTrue(validate_translation('TABLE 1 provides the flux.', '表1给出通量。'))

    def test_extended_supplementary_and_adjacent_cross_reference(self):
        sources = ('Extended Data F I G U R E A2. Slope.', 'SUPPLEMENTARY TABLE S2. Slope.',
                   'FIG. 2.1. Slope.', 'FIG. 1. Figure 2 compares curves.')
        targets = ('扩展数据图A2. 斜率。', '补充表S2. 斜率。', '图2.1. 斜率。', '图1. 图2比较曲线。')
        invalid = ('图A2. 斜率。', '补充图S2. 斜率。', '图2. 斜率。', '图1. FIG. 1. 图2比较曲线。')
        for source, target, wrong in zip(sources, targets, invalid):
            with self.subTest(source=source):
                self.assertEqual(validate_translation(source, target, caption=True), [])
                self.assertTrue(any(e.startswith('caption_label ') for e in
                                    validate_translation(source, wrong, caption=True)))
        self.assertEqual(validate_translation('FIG. 2. Figure 2 is shown above.',
                                              '图2. Figure 2显示在上方。', caption=True), [])

    def test_projects_only_corroborated_cached_labels(self):
        source = 'TABLE 1. A schematic of {v0}.'
        old = '表 TABLE 1. {v0}示意图。'
        expected = '表1. {v0}示意图。'
        self.assertEqual(project_cached_caption(source, old), expected)
        self.assertEqual(project_cached_caption(source, '表1. TABLE 1. {v0}示意图。'), expected)
        self.assertEqual(project_cached_caption(source, 'TABLE 1. {v0}示意图。'), expected)
        for unchanged in ('表 TABLE 2. {v0}示意图。', '图 TABLE 1. {v0}示意图。', expected):
            with self.subTest(unchanged=unchanged):
                self.assertEqual(project_cached_caption(source, unchanged), unchanged)

    def test_requires_caption_proof_at_every_shared_occurrence(self):
        title = {'id': '1', 'source': 'TABLE 1. A title.', 'caption': True}
        body = {**title, 'caption': False}
        options = {'source_language': 'en', 'target_language': 'zh-CN'}
        self.assertEqual(confirmed_caption_ids([title], **options), {'1'})
        self.assertFalse(confirmed_caption_ids([title, body], **options))
        self.assertFalse(confirmed_caption_ids([title], source_language='en', target_language='fr'))

    def test_propagates_confirmed_caption_to_keyed_provider(self):
        source = 'TABLE IV. NDVI under clear sky.'
        sid = segment_id(source)
        prompt, _ = _keyed_request([Segment(sid, source)], TranslationContext(
            source_language='en', target_language='zh-CN', domain=load_domain_pack('ecology'),
            caption_segment_ids=frozenset({sid})))
        payload = json.loads(prompt.split('待翻译 JSON：\n', 1)[1].splitlines()[0])
        self.assertEqual(payload[0]['caption_label'], '表IV')
        self.assertEqual(payload[0]['must_preserve']['abbreviation'], {'NDVI': 1})

    def test_qwen_restores_caption_and_body_acronym_independently(self):
        provider = QwenMTProvider(base_url='https://example.invalid/v1', api_key='fake-key', model='fake-mt')
        segment = Segment('caption', 'TABLE IV. Data from TABLE and NDVI.')
        context = TranslationContext(source_language='en', target_language='zh-CN',
                                     domain=load_domain_pack('ecology'), caption_segment_ids=frozenset({'caption'}))

        def translate(body):
            wire = body['messages'][0]['content']
            self.assertNotIn('TABLE', wire)
            return '[PLPROTECTED0001]. 数据来自[PLPROTECTED0002]和[PLPROTECTED0003]。'

        with patch.object(provider, '_request_translation', side_effect=translate) as mock:
            self.assertEqual(provider.translate([segment], context)[0].target, '表IV. 数据来自TABLE和NDVI。')
        mock.assert_called_once()

    def test_fresh_duplicate_is_rejected_and_legacy_cache_is_reused_raw(self):
        class Stub(TranslationProvider):
            calls = 0

            def translate(self, segments, context):
                self.calls += 1
                self.context = context
                return [Translation(segments[0].id, duplicate)]

        source = 'TABLE 1. Annual flux in {v0}.'
        duplicate = '表 TABLE 1. {v0}中的年通量。'
        sid = segment_id(source)
        provider = Stub()
        with tempfile.TemporaryDirectory() as root:
            segments, translations = (Path(root) / name for name in ('segments.jsonl', 'translations.jsonl'))
            row = {'id': sid, 'source': source}
            write_jsonl_atomic(segments, [row])
            options = dict(segments_path=segments, translations_path=translations, provider=provider,
                           domain=load_domain_pack('ecology'), contract_repair=False,
                           anchor_text={sid: {'{v0}': 'Example A'}}, caption_segment_ids=frozenset({sid}))
            with self.assertRaises(LocatedError) as error:
                translate_segment_file(**options)
            self.assertTrue(any('caption_label ' in e for e in error.exception.items[0]['errors']))
            self.assertEqual(provider.context.caption_segment_ids, {sid})
            write_jsonl_atomic(translations, [{**row, 'target': duplicate}])
            original = translations.read_bytes()
            self.assertEqual(translate_segment_file(**options), (1, 0))
            self.assertEqual(translations.read_bytes(), original)
            self.assertEqual(provider.calls, 1)
