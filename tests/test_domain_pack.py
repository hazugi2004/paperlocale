"""领域包本身必须可加载，且自带案例必须全部通过同一门禁。"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from paperlocale.contracts import match_glossary, validate_translation
from paperlocale.domains import load_domain_pack


class DomainPackTest(unittest.TestCase):
    def test_builtin_atmospheric_science_pack(self) -> None:
        pack = load_domain_pack("atmospheric-science")
        self.assertEqual(pack.pack_id, "atmospheric-science")
        self.assertGreater(len(pack.glossary), 803)
        self.assertEqual(len(pack.content_sha256), 64)
        self.assertGreaterEqual(len(pack.eval_cases), 5)
        for case in pack.eval_cases:
            self.assertEqual(
                validate_translation(case["source"], case["target"], pack),
                [],
                msg=case["source"],
            )

    def test_atmospheric_runs_can_reload_the_original_pack(self) -> None:
        # 本机 0.8.6 旧断点实际记录的哈希，避免归档内容被误改。
        fingerprint = "c671514759de3829d1b180c165eae73e42e366e40c65cff1f797ef52e1514006"
        old = load_domain_pack("atmospheric-science", recorded_sha256=fingerprint)
        current = load_domain_pack("atmospheric-science", recorded_sha256="unknown")
        self.assertEqual((old.version, old.content_sha256), ("1.1.0", fingerprint))
        self.assertEqual(len(old.glossary), 18)
        self.assertEqual(current, load_domain_pack("atmospheric-science"))
        source, target = "Potential evapotranspiration was estimated.", "估算了潜在蒸散量。"
        self.assertTrue(validate_translation(source, target, old))
        self.assertEqual(validate_translation(source, target, current), [])

    def test_version_two_checkpoint_recovers_the_760_term_pack(self) -> None:
        fingerprint = "efba76821f2d63f96d94025b6b62b82293302d981dcf0c0378405f51c87b52ad"
        old = load_domain_pack("atmospheric-science", recorded_sha256=fingerprint)
        self.assertEqual((old.version, old.content_sha256, len(old.glossary)), ("2.0.0", fingerprint, 760))

    def test_0819_checkpoint_recovers_the_216_pack(self) -> None:
        fingerprint = "ef1c85255b06600f11bc69a5de0179527310b5a4b6be34e393ebd4c4882f463f"
        old = load_domain_pack("atmospheric-science", recorded_sha256=fingerprint)
        self.assertEqual((old.version, old.content_sha256, len(old.glossary)), ("2.1.6", fingerprint, 803))

    def test_newly_archived_pack_can_be_loaded_by_its_checkpoint_hash(self) -> None:
        # 新版归档由数据目录命名；模拟后来发行的真实内容哈希，验证不必为每一版维护代码列表。
        base = Path(__file__).resolve().parents[1] / "src/paperlocale/packs/atmospheric-science"
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            packs = package / "packs"
            current = packs / "atmospheric-science"
            archived = packs / "atmospheric-science-12.4.3"
            shutil.copytree(base, current)
            shutil.copytree(base, archived)
            manifest = json.loads((archived / "manifest.json").read_text(encoding="utf-8"))
            manifest["version"] = "12.4.3"
            (archived / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (packs / "atmospheric-science-draft").mkdir()
            expected = load_domain_pack(archived)
            with patch("paperlocale.domains.resources.files", return_value=package):
                actual = load_domain_pack("atmospheric-science", recorded_sha256=expected.content_sha256)
                self.assertEqual(actual, expected)
                self.assertEqual(load_domain_pack("atmospheric-science"), load_domain_pack(current))

    def test_matching_uses_surface_variants_and_full_terms(self) -> None:
        pack = load_domain_pack("atmospheric-science")
        source = (
            "Compound hot–dry events, conditional probabilities, and\n"
            "wet‑bulb temperature; spatiotemporal resolution; "
            "https://example.test/soil-moisture"
        )
        matches = {surface: entry.target for surface, entry in match_glossary(source, pack)}
        self.assertEqual(matches, {
            "Compound hot–dry events": "复合干热事件",
            "conditional probabilities": "条件概率",
            "wet‑bulb temperature": "湿球温度",
            "spatiotemporal resolution": "时空分辨率",
        })
        source = "Virtual potential temperature and potential temperature were estimated."
        target = "估算了虚温位温。"
        # 长词中的“位温”不改变匹配范围，独立出现的英文短词也须生效。
        self.assertEqual([entry.source for _, entry in match_glossary(source, pack)],
                         ["virtual potential temperature", "potential temperature"])
        self.assertTrue(validate_translation(source, "估算了虚温。", pack))
        self.assertEqual(validate_translation(source, target, pack), [])
        errors = validate_translation("Compound hot–dry events occurred.", "发生了高温事件。", pack)
        self.assertEqual(len(errors), 1)
        self.assertIn("复合干热事件", errors[0])

    def test_uppercase_heading_terms_do_not_become_abbreviations(self) -> None:
        pack = load_domain_pack("atmospheric-science")
        source = "GROSS PRIMARY PRODUCTIVITY (GPP) AND SOIL MOISTURE"
        self.assertEqual(validate_translation(source, "总初级生产力（GPP）与土壤湿度", pack), [])
        errors = validate_translation(source, "总初级生产力与土壤湿度", pack)
        self.assertEqual(len(errors), 1)
        self.assertIn("GPP", errors[0])

    def test_builtin_ecology_pack(self) -> None:
        pack = load_domain_pack("ecology")
        self.assertEqual(pack.pack_id, "ecology")
        self.assertEqual((pack.source_language, pack.target_language), ("en", "zh-CN"))
        self.assertGreaterEqual(len(pack.glossary), 10)
        self.assertGreaterEqual(len(pack.eval_cases), 3)
        for case in pack.eval_cases:
            self.assertEqual(
                validate_translation(case["source"], case["target"], pack),
                [],
                msg=case["source"],
            )

    def test_content_hash_changes_when_pack_content_changes(self) -> None:
        """同一 id/version 下改写提示词也必须产生不同内容身份。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "manifest.json").write_text(
                json.dumps(
                    {
                        "id": "test-pack",
                        "version": "1.0.0",
                        "source_language": "en",
                        "target_language": "zh-CN",
                    }
                ),
                encoding="utf-8",
            )
            (root / "glossary.tsv").write_text(
                "source\ttarget\trequired\tnote\nsoil moisture\t土壤湿度\ttrue\t\n",
                encoding="utf-8",
            )
            (root / "eval_cases.jsonl").write_text(
                '{"source":"soil moisture","target":"土壤湿度"}\n',
                encoding="utf-8",
            )
            (root / "prompt.txt").write_text("第一版提示", encoding="utf-8")
            first = load_domain_pack(root).content_sha256
            (root / "prompt.txt").write_text("第二版提示", encoding="utf-8")
            second = load_domain_pack(root).content_sha256
            self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
