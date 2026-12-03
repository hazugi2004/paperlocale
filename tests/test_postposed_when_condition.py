"""重试只允许复位含相同科学对象的完整条件分句，检验原候选证据和缓存复用。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from paperlocale.contracts import FORMULA_RE, read_jsonl, segment_id, write_jsonl_atomic
from paperlocale.diagnostics import LocatedError
from paperlocale.domains import load_domain_pack
from paperlocale.pipeline import _postpose_when_condition, translate_segment_file
from paperlocale.providers import Translation, TranslationProvider


SOURCE = ("We tested the impact of nitrogen on{v0}. Simulations differed, suggesting that the "
          "inclusion of nitrogen has a large effect on{v1} when there is a coincidental and large "
          "difference in{v2} between the CTL and VGT simulations.")
TARGET = ("研究了氮素对{v0}的影响。模拟结果不同，表明当CTL和VGT模拟的{v2}也存在较大差异时，"
          "纳入氮素会对{v1}产生较大影响。")
CORRECT = ("研究了氮素对{v0}的影响。模拟结果不同，表明纳入氮素会对{v1}产生较大影响，"
           "这种情况出现在CTL和VGT模拟的{v2}也存在较大差异时。")


class WhenConditionTests(unittest.TestCase):
    def test_complete_clauses_keep_roles_spacing_and_punctuation(self):
        variants = [
            (TARGET, CORRECT),
            (TARGET.replace("表明当CTL和VGT", "提示： 当 CTL 与 VGT ").replace("时，", " 时, ")
             .replace("会对{v1}产生较大影响", "对 {v1} 的影响较大"),
             CORRECT.replace("表明纳入", "提示： 纳入").replace("会对{v1}产生较大影响", "对 {v1} 的影响较大")
             .replace("CTL和VGT", "CTL 与 VGT ")),
        ]
        for before, expected in variants:
            with self.subTest(before=before):
                corrected, evidence = _postpose_when_condition(SOURCE, before)
                self.assertEqual(corrected, expected)
                self.assertEqual(evidence["effect_anchor"], "{v1}")
                self.assertEqual(evidence["difference_anchor"], "{v2}")

    def test_ambiguous_scientific_roles_and_nonlocal_anchor_changes_are_declined(self):
        cases = [
            (SOURCE, CORRECT), (SOURCE, TARGET.replace("{v0}", "{v2}")),
            (SOURCE, TARGET.replace("{v2}", "")), (SOURCE, TARGET + "{v0}"),
            (SOURCE, TARGET.replace("较大差异", "很小的差异")),
            (SOURCE, TARGET.replace("较大差异时", "较大差异且气温较高时")),
            (SOURCE, TARGET.replace("表明当", "表明只有当")), (SOURCE, TARGET.replace("表明", "并不表明")),
            (SOURCE, TARGET.replace("纳入氮素", "纳入降水")), (SOURCE, TARGET.replace("也存在", "并不存在")),
            (SOURCE, TARGET.replace("CTL和VGT", "CTL与CTL")), (SOURCE, TARGET.replace("时，", "时。")),
            (SOURCE, TARGET.replace("会对", "不会对")), (SOURCE, TARGET.replace("氮素对{v0}", "气候对{v0}")),
            (SOURCE.replace(" when ", " only when "), TARGET), (SOURCE.replace(" when ", " even when "), TARGET),
            (SOURCE.replace("a large effect", "a small effect"), TARGET),
            (SOURCE.replace("suggesting that", "not suggesting that"), TARGET),
        ]
        for source, target in cases:
            with self.subTest(source=source, target=target):
                self.assertIsNone(_postpose_when_condition(source, target))

    def test_retry_retains_candidates_and_never_calls_again_for_valid_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sid = segment_id(SOURCE)
            initial = "首稿仅有{v0}。"
            cache = root / "translations.jsonl"
            segments = root / "segments.jsonl"
            write_jsonl_atomic(segments, [{"source": SOURCE, "id": sid}])
            provider = Mock(spec=TranslationProvider, max_batch_segments=None, max_batch_characters=None)
            provider.provenance.return_value = {"provider": "offline-test"}
            settings = dict(segments_path=segments, translations_path=cache, provider=provider,
                            domain=load_domain_pack("atmospheric-science"),
                            anchor_text={sid: {"{v0}": "X", "{v1}": "Y", "{v2}": "Z"}})
            # 还原锚点的括号校验在顺序校验之后；额外的半个括号不能因换序而逃过复核。
            provider.translate.side_effect = [[Translation(sid, initial)], [Translation(sid, TARGET + "（")]]
            with self.assertRaises(LocatedError):
                translate_segment_file(**settings)
            self.assertEqual(provider.translate.call_count, 2)
            self.assertFalse(cache.exists())
            provider.reset_mock()
            provider.translate.side_effect = [[Translation(sid, initial)], [Translation(sid, TARGET)]]
            self.assertEqual(translate_segment_file(**settings), (0, 1))
            row, = read_jsonl(cache)
            self.assertEqual(row["target"], CORRECT)
            self.assertEqual(FORMULA_RE.findall(row["target"]), FORMULA_RE.findall(SOURCE))
            self.assertEqual([v["target"] for v in row["attempts"]], [initial, TARGET])
            self.assertEqual(row["contract_repair"], "postposed_when_condition")
            self.assertEqual(row["normalization"]["kind"], row["contract_repair"])
            self.assertFalse((root / "rejected_translations.jsonl").exists())
            self.assertEqual(translate_segment_file(**settings), (1, 0))
            self.assertEqual(provider.translate.call_count, 2)
