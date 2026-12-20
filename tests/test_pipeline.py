"""片段翻译断点必须只复用通过门禁的结果。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from paperlocale.contracts import (
    read_jsonl,
    segment_id,
    validate_translation_files,
    write_jsonl_atomic,
)
from paperlocale.domains import load_domain_pack
from paperlocale.pipeline import make_batches, translate_segment_file
from paperlocale.providers import (
    Segment,
    Translation,
    TranslationContext,
    TranslationProvider,
)


class _MappingProvider(TranslationProvider):
    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping
        self.calls = 0

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        self.calls += 1
        return [Translation(segment.id, self.mapping[segment.source]) for segment in segments]


class _SingleSegmentProvider(_MappingProvider):
    """模拟每次只允许一条消息的专用翻译模型。"""

    max_batch_segments = 1

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        if len(segments) != 1:
            raise AssertionError("流水线未遵守 Provider 的单片段上限")
        return super().translate(segments, context)


class _RepairingProvider(TranslationProvider):
    """首轮返回坏候选，收到同一 Provider 修复反馈后返回合格译文。"""

    def __init__(self, source: str, initial: str, repaired: str) -> None:
        self.source = source
        self.initial = initial
        self.repaired = repaired
        self.contexts: list[TranslationContext] = []

    def translate(
        self,
        segments: list[Segment],
        context: TranslationContext,
    ) -> list[Translation]:
        self.contexts.append(context)
        target = self.repaired if context.repair_feedback else self.initial
        return [Translation(segment.id, target) for segment in segments]


class PipelineTest(unittest.TestCase):
    def test_untranslated_model_word_uses_existing_targeted_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path, target_path = root / "segments.jsonl", root / "translations.jsonl"
            source = "The two flows are coupled."
            sid = segment_id(source)
            bad = "这两种流量是combined结果。"
            good = "两种流量相互耦合。"
            write_jsonl_atomic(source_path, [{"id": sid, "source": source}])
            domain = load_domain_pack("atmospheric-science")
            provider = _RepairingProvider(source, bad, good)
            self.assertEqual(translate_segment_file(segments_path=source_path, translations_path=target_path,
                                                   provider=provider, domain=domain), (0, 1))
            self.assertEqual(len(provider.contexts), 2)
            previous, errors = provider.contexts[1].repair_feedback[sid]
            self.assertEqual(previous, bad)
            self.assertTrue(errors[0].startswith("mixed_prose "))
            self.assertEqual(read_jsonl(target_path)[0]["target"], good)
            self.assertFalse((root / "rejected_translations.jsonl").exists())

            write_jsonl_atomic(target_path, [{"id": sid, "source": source, "target": bad}])
            cached = _SingleSegmentProvider({source: good})
            self.assertEqual(translate_segment_file(segments_path=source_path, translations_path=target_path,
                                                   provider=cached, domain=domain), (0, 1))
            self.assertEqual(cached.calls, 1)
            self.assertEqual(read_jsonl(target_path)[0]["target"], good)
            archive = read_jsonl(root / "quantity_cache_rejections.jsonl")
            self.assertEqual(archive[0]["origin"], "cached_prose_validation")
            self.assertEqual(archive[0]["target"], bad)

    def test_old_quantity_cache_is_archived_and_only_invalid_row_retranslated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/'segments.jsonl'; target=root/'translations.jsonl'
            good={"id":segment_id("Index {v1}."),"source":"Index {v1}.","target":"指数{v1}。"}
            bad={"id":segment_id("Within 50 km."),"source":"Within 50 km.","target":"50范围内km。"}
            write_jsonl_atomic(source,[{"id":x['id'],"source":x['source']} for x in [good,bad]])
            write_jsonl_atomic(target,[good,bad])
            provider=_SingleSegmentProvider({bad['source']:"在50千米范围内。"})
            reused,translated=translate_segment_file(segments_path=source,translations_path=target,
                provider=provider,domain=load_domain_pack('atmospheric-science'))
            self.assertEqual((reused,translated),(1,1))
            self.assertEqual(read_jsonl(target)[0],good)
            archive=read_jsonl(root/'quantity_cache_rejections.jsonl')
            self.assertEqual(archive[0]['target'],bad['target'])
            self.assertEqual(archive[0]['origin'],'cached_quantity_validation')
            self.assertEqual(provider.calls,1)

    def test_batches_respect_character_limit(self) -> None:
        segments = [Segment(str(index), "x" * 10) for index in range(5)]
        batches = make_batches(segments, max_segments=10, max_characters=25)
        self.assertEqual([len(batch) for batch in batches], [2, 2, 1])

    def test_provider_batch_limit_overrides_user_batch_size(self) -> None:
        """用户给出的大批次不能越过 Provider 自身的更严上限。"""

        sources = (
            "Soil moisture was 10 mm.",
            "Air temperature was 20 °C.",
        )
        provider = _SingleSegmentProvider(
            {
                sources[0]: "土壤湿度为10 mm。",
                sources[1]: "气温为20 °C。",
            }
        )
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(
                segments,
                [{"id": segment_id(source), "source": source} for source in sources],
            )
            self.assertEqual(
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                    max_segments=200,
                ),
                (0, 2),
            )
            self.assertEqual(provider.calls, 2)

    def test_provider_character_limit_keeps_a_long_segment_whole(self) -> None:
        pairs = {
            'Rain was 3 mm.': '降雨量为3 mm。',
            'Air was cool.': '空气凉爽。',
            'The site remained wet throughout the measurement.': '观测期间站点一直保持湿润。',
        }
        provider = _MappingProvider(pairs)
        provider.max_batch_characters = 20
        with tempfile.TemporaryDirectory() as directory:
            segments = Path(directory) / 'segments.jsonl'
            target = Path(directory) / 'translations.jsonl'
            write_jsonl_atomic(segments, [{'id': segment_id(s), 'source': s} for s in pairs])
            self.assertEqual(translate_segment_file(
                segments_path=segments, translations_path=target, provider=provider,
                domain=load_domain_pack('atmospheric-science'), max_characters=30,
            ), (0, 3))
            self.assertEqual(provider.calls, 3)
            self.assertEqual([row['source'] for row in read_jsonl(target)], list(pairs))

    def test_fail_fast_saves_progress_without_repair_call(self) -> None:
        """作者姓名误判也必须先保存证据；调用方禁重试时只调用一次模型。"""
        good = "Soil moisture was 10 mm."
        author = "William W. L. Cheung, Thomas L. Frolicher and Isabella Morgante"
        provider = _MappingProvider({good: "土壤湿度为10 mm。", author: author})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments, target = root / "segments.jsonl", root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": segment_id(s), "source": s} for s in (good, author)])
            with self.assertRaisesRegex(ValueError, "confirm-passthrough"):
                translate_segment_file(segments_path=segments, translations_path=target,
                    provider=provider, domain=load_domain_pack("atmospheric-science"), contract_repair=False)
            self.assertEqual(provider.calls, 1)
            self.assertEqual([r["source"] for r in read_jsonl(target)], [good])
            self.assertEqual(read_jsonl(root / "rejected_translations.jsonl")[0]["source"], author)

    def test_resume_does_not_call_provider_twice(self) -> None:
        source = "Soil moisture was 10 mm."
        target = "土壤湿度为10 mm。"
        provider = _MappingProvider({source: target})
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": segment_id(source), "source": source}])
            first = translate_segment_file(
                segments_path=segments,
                translations_path=translations,
                provider=provider,
                domain=domain,
            )
            second = translate_segment_file(
                segments_path=segments,
                translations_path=translations,
                provider=provider,
                domain=domain,
            )
            self.assertEqual(first, (0, 1))
            self.assertEqual(second, (1, 0))
            self.assertEqual(provider.calls, 1)
            self.assertEqual(len(read_jsonl(translations)), 1)

    def test_batch_failure_saves_valid_rows_and_rejected_candidate(self) -> None:
        """单条失败不能迫使同批其他合格译文再次调用高成本模型。"""

        sources = (
            "Soil moisture was 10 mm.",
            "Air temperature was 20 °C.",
            "Precipitation was 30 mm.",
        )
        mapping = {
            sources[0]: "土壤湿度为10 mm。",
            sources[1]: "气温发生变化。",
            sources[2]: "降水量为30 mm。",
        }
        provider = _MappingProvider(mapping)
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(
                segments,
                [{"id": segment_id(source), "source": source} for source in sources],
            )

            with self.assertRaisesRegex(ValueError, "合格译文已保存"):
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                )

            accepted = read_jsonl(translations)
            rejected_path = root / "rejected_translations.jsonl"
            rejected = read_jsonl(rejected_path)
            self.assertEqual([row["source"] for row in accepted], [sources[0], sources[2]])
            self.assertTrue(all('contract_repair' not in row for row in accepted))
            self.assertEqual(rejected[0]["source"], sources[1])
            self.assertTrue(rejected[0]["errors"])

            provider.mapping[sources[1]] = "气温为20 °C。"
            self.assertEqual(
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                ),
                (2, 1),
            )
            self.assertEqual(len(read_jsonl(translations)), 3)
            self.assertFalse(rejected_path.exists())

    def test_contract_failure_is_repaired_by_the_same_provider(self) -> None:
        """失败片段携带候选和错误定向重试，不重译同批已合格片段。"""

        source = "The NDVI value was 2.0."
        provider = _RepairingProvider(
            source,
            initial="该值为2.0。",
            repaired="NDVI值为2.0。",
        )
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": segment_id(source), "source": source}])

            self.assertEqual(
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                ),
                (0, 1),
            )
            self.assertEqual(len(provider.contexts), 2)
            feedback = provider.contexts[1].repair_feedback[segment_id(source)]
            self.assertEqual(feedback[0], "该值为2.0。")
            self.assertTrue(any("NDVI" in error for error in feedback[1]))
            row, = read_jsonl(translations)
            self.assertEqual(row["target"], "NDVI值为2.0。")
            self.assertEqual(row["contract_repair"], "provider_retry")
            self.assertFalse((root / "rejected_translations.jsonl").exists())

    def test_invented_placeholder_enters_provider_repair_with_real_anchor_unchanged(self):
        source = 'The anomaly {v0} was stronger over forests.'
        initial = '森林上方的异常{v0}更强，该异常记作{v0_PLACEHOLDER}。'
        repaired = '森林上方的异常{v0}更强。'
        sid = segment_id(source)
        provider = _RepairingProvider(source, initial, repaired)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / 'segments.jsonl'
            translations = root / 'translations.jsonl'
            write_jsonl_atomic(segments, [{'id': sid, 'source': source}])

            self.assertEqual(translate_segment_file(
                segments_path=segments, translations_path=translations, provider=provider,
                domain=load_domain_pack('atmospheric-science'),
                anchor_text={sid: {'{v0}': 'SDanom'}},
            ), (0, 1))
            self.assertEqual(len(provider.contexts), 2)
            self.assertEqual(provider.contexts[-1].repair_feedback[sid][1],
                             ("restored_content unexpected placeholder: ['{v0_placeholder}']",))
            self.assertEqual(read_jsonl(translations)[0]['target'], repaired)

            # 旧版缓存中的同一坏行也应先完整留档，再定向重译。
            write_jsonl_atomic(translations, [{'id': sid, 'source': source, 'target': initial}])
            provider = _SingleSegmentProvider({source: repaired})
            self.assertEqual(translate_segment_file(
                segments_path=segments, translations_path=translations, provider=provider,
                domain=load_domain_pack('atmospheric-science'),
                anchor_text={sid: {'{v0}': 'SDanom'}},
            ), (0, 1))
            self.assertEqual(provider.calls, 1)
            rejected, = read_jsonl(root / 'quantity_cache_rejections.jsonl')
            self.assertEqual(rejected['target'], initial)
            self.assertEqual(read_jsonl(translations)[0]['target'], repaired)

    def test_abbreviation_recovery_keeps_first_draft_anchors_and_physical_direction(self) -> None:
        source = ('Recharge is {v0} where WTD is shallow and {v1} where WTD is deep. '
                  'Recharge can only occur when WTD is below the column (bottom depth 4.6 m).')
        first_sentence = '补给量分别为{v0}（WTD较浅）和{v1}（WTD较深）。'
        condition = '只有在地下水位低于土柱底部（底界深度为4.6 m）时，含水层才能补给土柱。'
        initial = first_sentence + condition
        retry = ('WTD较深时补给量为{v1}，WTD较浅时为{v0}。'
                 + condition.replace('只有在', '只有当 WTD 所对应的'))
        expected = initial.replace('只有在', '只有在 WTD 所对应的')
        cases = [
            ('source-confirmed', source, initial, retry, expected),
            ('source-confirmed-above', source.replace('below', 'above'), initial.replace('低于', '高于'),
             retry.replace('低于', '高于'), expected.replace('低于', '高于')),
            ('after-number', source, initial,
             retry.replace(' WTD 所对应的', '').replace('4.6 m', '4.6 m WTD'), None),
            ('retry-changed-direction', source, initial, retry.replace('低于', '高于'), None),
            ('source-disagrees-on-direction', source.replace('below', 'above'), initial, retry, None),
            ('negated-direction', source, initial.replace('低于', '不低于'), retry.replace('低于', '不低于'), None),
            ('two-identical-quantities', source + ' Another depth was 4.6 m.', initial + '另一深度为4.6 m。',
             retry + '另一深度为4.6 m。', None),
            ('abbreviation-only-in-other-sentence', source.replace('Recharge is', 'WTD recharge is')
             .replace('when WTD is below', 'when water is below'), initial, retry, None),
            ('extra-abbreviation', source, initial, retry + 'WTD。', None),
            ('retry-changed-result', source, initial, retry.replace('才能补给', '无法补给'), None),
            ('missing-physical-anchor', source, initial, retry.replace('{v1}', '{v0}'), None),
        ]
        for name, original, first, second, accepted in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                sid = segment_id(original)
                provider = _RepairingProvider(original, first, second)
                write_jsonl_atomic(root / 'segments.jsonl', [{'id': sid, 'source': original}])
                options = dict(segments_path=root / 'segments.jsonl', translations_path=root / 'translations.jsonl',
                               provider=provider, domain=load_domain_pack('atmospheric-science'),
                               anchor_text={sid: {'{v0}': '17 mm yr−1', '{v1}': '10 mm yr−1'}})
                if accepted is None:
                    with self.assertRaisesRegex(ValueError, '定向重试'):
                        translate_segment_file(**options)
                    row, = read_jsonl(root / 'rejected_translations.jsonl')
                    self.assertEqual([attempt['target'] for attempt in row['attempts']], [first, second])
                else:
                    self.assertEqual(translate_segment_file(**options), (0, 1))
                    row, = read_jsonl(options['translations_path'])
                    self.assertEqual(row['target'], accepted)
                    self.assertEqual(row['contract_repair'], 'restored_abbreviation_referent')
                    evidence = row['normalization']
                    self.assertEqual(set(evidence), {'kind', 'abbreviation', 'quantity', 'offset', 'inserted'})
                    self.assertEqual(evidence['kind'], row['contract_repair'])
                    at = evidence['offset']
                    self.assertEqual(first[:at] + evidence['inserted'] + first[at:], accepted)
                    self.assertEqual(translate_segment_file(**options), (1, 0))
                self.assertEqual(len(provider.contexts), 2)

    def test_duplicate_anchor_closer_is_normalized_on_either_model_attempt(self) -> None:
        source = 'The test used a resistor (200{v0}.'
        sid = segment_id(source)
        duplicate = '测试使用了（200{v0}）的电阻。'
        corrected = '测试使用了（200{v0}的电阻。'
        for initial, expected_calls in ((duplicate, 1), ('测试使用了电阻。', 2)):
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                segments, target = root / 'segments.jsonl', root / 'translations.jsonl'
                write_jsonl_atomic(segments, [{'id': sid, 'source': source}])
                provider = _RepairingProvider(source, initial, duplicate)
                self.assertEqual(translate_segment_file(
                    segments_path=segments, translations_path=target, provider=provider,
                    domain=load_domain_pack('atmospheric-science'), anchor_text={sid: {'{v0}': ' Ω)'}},
                ), (0, 1))
                self.assertEqual(len(provider.contexts), expected_calls)
                row, = read_jsonl(target)
                self.assertEqual(row['target'], corrected)
                self.assertEqual(row['normalization'], {
                    'kind': 'duplicate_anchor_closer', 'anchor': '{v0}', 'removed': '）',
                })
                self.assertFalse((root / 'rejected_translations.jsonl').exists())

    def test_duplicate_anchor_closer_requires_unique_unmatched_candidate(self) -> None:
        source = 'The test used a resistor (200{v0}.'
        domain = load_domain_pack('atmospheric-science')
        for label, original, reply, anchors, repair, accepted in (
            ('existing valid', source, '测试使用了（200{v0}的电阻。', {'{v0}': ' Ω)'}, True, True),
            ('source has outer closer', 'The test used ((the resistor 200{v0}).',
             '测试使用了（（电阻200{v0}）。', {'{v0}': ' Ω)'}, True, True),
            ('outer closer after source punctuation', 'The test used ((the resistor 200{v0}.)',
             '测试使用了（200{v0}）的电阻。', {'{v0}': ' Ω)'}, True, False),
            ('disabled', source, '测试使用了（200{v0}）的电阻。', {'{v0}': ' Ω)'}, False, False),
            ('wrong number', source, '测试使用了（201{v0}）的电阻。', {'{v0}': ' Ω)'}, True, False),
            ('missing source punctuation', 'The (200{v0} resistor was used.',
             '测试使用了（200{v0}）的电阻。', {'{v0}': ' Ω)'}, True, False),
            ('legitimate outer closer and different error', source,
             '测试使用了（（200{v0}）的电阻）。', {'{v0}': ' Ω)'}, True, False),
            ('multiple candidates', source + ' The second resistor (300{v1}.',
             '测试使用了（200{v0}）的电阻和（300{v1}）的第二个电阻。',
             {'{v0}': ' Ω)', '{v1}': ' Ω)'}, True, False),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                segments, target = root / 'segments.jsonl', root / 'translations.jsonl'
                sid = segment_id(original)
                provider = _MappingProvider({original: reply})
                write_jsonl_atomic(segments, [{'id': sid, 'source': original}])
                options = dict(segments_path=segments, translations_path=target, provider=provider,
                               domain=domain, anchor_text={sid: anchors}, contract_repair=repair)
                if accepted:
                    self.assertEqual(translate_segment_file(**options), (0, 1))
                    row, = read_jsonl(target)
                    self.assertEqual(row['target'], reply)
                    self.assertNotIn('normalization', row)
                else:
                    with self.assertRaisesRegex(ValueError, '内容校验失败|未通过门禁'):
                        translate_segment_file(**options)
                    rejection, = read_jsonl(root / 'rejected_translations.jsonl')
                    self.assertEqual(rejection['target'], reply)
                    self.assertEqual(provider.calls, 2 if repair else 1)

    def test_unpaired_appendix_citation_keeps_fixed_year_and_normal_brackets(self) -> None:
        # 出版社在附录指引后的固定年份里留下孤立右括号，译文会自动补全括号。
        prose = 'Area increased according to Appendix D; Rao and Lee, {v0}.'
        target = '面积增加（附录D；Rao and Lee, {v0}。'
        for source, reply, repair, expected, calls in (
            (prose, target, True, '面积增加，见附录D；Rao and Lee, {v0}。', 1),
            (prose, target.replace('（附录', '(见附录'), True, '面积增加，见附录D；Rao and Lee, {v0}。', 1),
            (prose, target, False, None, 1),
            (prose.replace('Appendix D', '(Appendix D'), target, True, target, 1),
            (prose, target.replace('附录D', '附录C'), True, None, 2),
            (prose, target.replace('Rao and Lee', 'Rao and Lin'), True, None, 2),
            (prose + ' The sample had 40 cases.', target + '样本含41例。', True, None, 2),
            ('The prior paragraph ends here.) ' + prose, target, True, None, 2),
        ):
            with self.subTest(source=source, reply=reply, repair=repair), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                segments, translations = root / 'segments.jsonl', root / 'translations.jsonl'
                sid = segment_id(source)
                anchors = {'{v0}': '2021a)'}
                write_jsonl_atomic(segments, [{'id': sid, 'source': source}])
                provider = _MappingProvider({source: reply})
                options = dict(segments_path=segments, translations_path=translations, provider=provider,
                               domain=load_domain_pack('atmospheric-science'), anchor_text={sid: anchors},
                               contract_repair=repair)
                if expected is None:
                    with self.assertRaisesRegex(ValueError, '内容校验失败|未通过门禁'):
                        translate_segment_file(**options)
                    rejected, = read_jsonl(root / 'rejected_translations.jsonl')
                    self.assertEqual(rejected['target'], reply)
                else:
                    self.assertEqual(translate_segment_file(**options), (0, 1))
                    row, = read_jsonl(translations)
                    self.assertEqual(row['target'], expected)
                    if reply == expected:
                        self.assertNotIn('normalization', row)
                    else:
                        self.assertEqual(row['normalization']['kind'], 'unpaired_appendix_citation')
                        self.assertEqual(row['normalization']['anchor'], '{v0}')
                self.assertEqual(provider.calls, calls)

    def test_duplicate_anchor_closer_does_not_rewrite_existing_rows(self) -> None:
        source = 'The test used a resistor (200{v0}.'
        sid = segment_id(source)
        for manually_covered in (frozenset(), frozenset({sid})):
            with self.subTest(manually_covered=manually_covered), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                segments, target = root / 'segments.jsonl', root / 'translations.jsonl'
                original = {'id': sid, 'source': source, 'target': '测试使用了（200{v0}）的电阻。'}
                write_jsonl_atomic(segments, [{'id': sid, 'source': source}])
                write_jsonl_atomic(target, [original])
                provider = _MappingProvider({source: '测试使用了（200{v0}的电阻。'})
                result = translate_segment_file(
                    segments_path=segments, translations_path=target, provider=provider,
                    domain=load_domain_pack('atmospheric-science'), anchor_text={sid: {'{v0}': ' Ω)'}},
                    manually_covered=manually_covered,
                )
                if manually_covered:
                    self.assertEqual(result, (1, 0))
                    self.assertEqual(provider.calls, 0)
                    self.assertEqual(read_jsonl(target), [original])
                else:
                    self.assertEqual(result, (0, 1))
                    self.assertEqual(provider.calls, 1)
                    archive, = read_jsonl(root / 'quantity_cache_rejections.jsonl')
                    self.assertEqual(archive['target'], original['target'])
                    self.assertNotIn('normalization', read_jsonl(target)[0])

    def test_second_contract_failure_keeps_both_attempts(self) -> None:
        """一次定向重试仍失败时停止，并把两轮候选留作审计证据。"""

        source = "The NDVI value was 2.0."
        provider = _RepairingProvider(source, initial="该值为2.0。", repaired="数值为2.0。")
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": segment_id(source), "source": source}])

            with self.assertRaisesRegex(ValueError, "定向重试后仍有"):
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                )
            rejected = read_jsonl(root / "rejected_translations.jsonl")
            self.assertEqual(len(rejected[0]["attempts"]), 2)
            self.assertEqual(len(provider.contexts), 2)

    def test_preserve_policy_skips_provider_and_body_glossary_for_references(self) -> None:
        """参考文献原样写入，正文仍走模型和领域术语门禁。"""

        body = "Soil moisture was 10 mm."
        reference = (
            "Smith, A., 2020: Soil moisture observations in a dry region. "
            "J. Hydrol., 12, 10–20, https://doi.org/10.1000/example."
        )
        provider = _MappingProvider({body: "土壤湿度为10 mm。"})
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(
                segments,
                [
                    {"id": segment_id(reference), "source": reference},
                    {"id": segment_id(body), "source": body},
                ],
            )
            result = translate_segment_file(
                segments_path=segments,
                translations_path=translations,
                provider=provider,
                domain=domain,
                reference_segment_ids={segment_id(reference)},
                reference_policy="preserve",
            )
            self.assertEqual(result, (0, 2))
            self.assertEqual(provider.calls, 1)
            rows = {row["id"]: row for row in read_jsonl(translations)}
            self.assertEqual(rows[segment_id(reference)]["target"], reference)
            validate_translation_files(
                segments,
                translations,
                domain,
                reference_segment_ids={segment_id(reference)},
                reference_policy="preserve",
            )

    def test_translate_titles_skips_body_domain_gate_for_reference_rows(self) -> None:
        """标题翻译保留书目信息，但参考文献不强制使用正文术语译法。"""

        reference = (
            "Smith, A., 2020: Gross primary productivity under drought. "
            "J. Climate, 12, 10–20, https://doi.org/10.1000/example."
        )
        target = (
            "Smith, A., 2020: 干旱条件下的生产力研究. "
            "J. Climate, 12, 10–20, https://doi.org/10.1000/example."
        )
        provider = _MappingProvider({reference: target})
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(
                segments,
                [{"id": segment_id(reference), "source": reference}],
            )
            translate_segment_file(
                segments_path=segments,
                translations_path=translations,
                provider=provider,
                domain=domain,
                reference_segment_ids={segment_id(reference)},
                reference_policy="translate-titles",
            )
            self.assertEqual(read_jsonl(translations)[0]["target"], target)
            validate_translation_files(
                segments,
                translations,
                domain,
                reference_segment_ids={segment_id(reference)},
                reference_policy="translate-titles",
            )

    def test_rejected_nontranslatable_segment_can_resume_as_passthrough(self) -> None:
        """人工透传不能放宽门禁，但可接管尚未保存的真实失败片段。"""

        source = (
            "Alice Smith, Bob Jones, Carol White, David Brown, "
            "Edward Green, and Frances Black"
        )
        sid = segment_id(source)
        provider = _MappingProvider({source: source})
        domain = load_domain_pack("atmospheric-science")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": sid, "source": source}])

            with self.assertRaisesRegex(ValueError, "未通过门禁"):
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                )
            rejected = root / "rejected_translations.jsonl"
            self.assertTrue(rejected.is_file())

            self.assertEqual(
                translate_segment_file(
                    segments_path=segments,
                    translations_path=translations,
                    provider=provider,
                    domain=domain,
                    passthrough_segment_ids={sid},
                ),
                (0, 1),
            )
            # 0.4.2 先用同一 Provider 做一次定向合同修复；两次候选
            # 均失败后才等待透传确认，不再反复调用模型。
            self.assertEqual(provider.calls, 2)
            self.assertFalse(rejected.exists())
            self.assertEqual(read_jsonl(translations)[0]["target"], source)
            validate_translation_files(
                segments,
                translations,
                domain,
                passthrough_segment_ids={sid},
            )
            write_jsonl_atomic(
                translations,
                [{"id": sid, "source": source, "target": "作者名单"}],
            )
            with self.assertRaisesRegex(ValueError, "必须与原文完全相同"):
                validate_translation_files(
                    segments,
                    translations,
                    domain,
                    passthrough_segment_ids={sid},
                )


if __name__ == "__main__":
    unittest.main()
