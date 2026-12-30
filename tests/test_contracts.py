"""核心门禁测试不调用任何外部模型或 PDF 服务。"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from paperlocale.contracts import (
    protected_counts,
    segment_id,
    source_term_is_present,
    validate_translation,
    validate_translation_files,
    write_jsonl_atomic,
)
from paperlocale.domains import GlossaryEntry, load_domain_pack


class TranslationContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.domain = load_domain_pack("atmospheric-science")

    def test_scaled_area_equivalence_and_information_loss(self) -> None:
        """复现第30篇：倍率、平方和数值都必须保留，而非补一个km字符。"""
        source = "Land increases by 2-5.7 million square kilometers{v1}."
        for target in ("面积增加2-5.7百万平方千米{v1}。", "面积增加2-5.7百万km²{v1}。"):
            self.assertEqual(validate_translation(source, target), [])
        for target in ("面积增加2-5.7平方千米{v1}。", "面积增加2-5.7百万km{v1}。",
                       "面积增加2-5.8百万km²{v1}。", "面积增加2-5.7十亿km²{v1}。"):
            self.assertTrue(validate_translation(source, target))
        self.assertEqual(validate_translation("Volume is 3 cubic metres.", "体积为3立方米。"), [])

    def test_fixed_unit_sentence_stop_is_distinct_from_a_decimal(self) -> None:
        source = "Report the concentration {v0}.{v1} is the mean residence time."
        target = "浓度为{v0}。{v1}是平均停留时间。"
        known = {"{v0}": "(µmol m−3)", "{v1}": " θC"}
        self.assertEqual(validate_translation(source, target, anchor_text=known), [])
        for unclear in (None, {"{v0}": "12", "{v1}": "5"},
                        {"{v0}": "(a)", "{v1}": " θC"}):
            with self.subTest(unclear=unclear):
                self.assertTrue(any(error.startswith("scientific_literal ") for error in
                                    validate_translation(source, target, anchor_text=unclear)))

    def test_url_only_and_mixed_prose(self) -> None:
        """纯网址允许原样保留；网址损坏及漏译正文仍拒绝。"""
        source = "www.nature.com/scientificdata www.nature.com/scientificdata/"
        self.assertEqual(validate_translation(source, source), [])
        self.assertTrue(validate_translation(source, "www.nature.com/scientificdata"))
        prose = "The following dataset describes future compound climate extremes. " + source
        self.assertTrue(any("缺少中文" in e for e in validate_translation(prose, prose)))

    def test_unsupported_lowercase_word_inside_chinese_prose(self) -> None:
        source = "The coupled flow {v0} crosses both layers."
        for target in ("土壤中的combined流量{v0}跨越两层。", "土壤中的 combined 流量{v0}跨越两层。"):
            with self.subTest(target=target):
                errors = validate_translation(source, target)
                self.assertEqual(len(errors), 1)
                self.assertTrue(errors[0].startswith("mixed_prose "))
        self.assertEqual(validate_translation(source, "土壤中的合流量{v0}跨越两层。"), [])

    def test_mixed_prose_respects_supported_scientific_words(self) -> None:
        domain = replace(self.domain, glossary=(GlossaryEntry("radiative correction", "用calib校正", True, ""),))
        examples = (
            ("We used xarray and the Medlyn model.", "我们用xarray计算Medlyn模型。", {}),
            ("The amount is expressed in moles.", "该物质的量用mol表示。", {}),
            ("The indexed variable is {v0}.", "模型用root命名变量{v0}。", {"anchor_text": {"{v0}": "root"}}),
            ("Apply the radiative correction.", "模型用calib校正。", {"domain": domain}),
            ("Use the predictor.", "模型用ABC预测。", {}),
        )
        for source, target, kwargs in examples:
            with self.subTest(target=target):
                self.assertEqual(validate_translation(source, target, **kwargs), [])
        self.assertTrue(any(error.startswith("mixed_prose ")
                            for error in validate_translation("Use a new method.", "模型用calib校正。", domain)))

    def test_data_field_stays_exact_and_copyable(self) -> None:
        source = "We used the daytime partitioning reference variable (GPP_DT_VUT_REF)."
        self.assertEqual(validate_translation(source, "采用日间分割参考变量（GPP_DT_VUT_REF）。"), [])
        for field in ("GPP_DT_VUT_ REF", "GPP_DT_VUT_REF、GPP_DT_VUT_REF", "GPP_VUT_DT_REF"):
            with self.subTest(field=field):
                errors = validate_translation(source, f"采用日间分割参考变量（{field}）。")
                self.assertTrue(any(error.startswith("data_field ") for error in errors))

    def test_segment_id_normalizes_line_endings(self) -> None:
        self.assertEqual(segment_id(" A\r\nB "), segment_id("A\nB"))

    def test_formula_loss_is_rejected(self) -> None:
        errors = validate_translation("Index {v1} equals 2.5 mm.", "指数等于2.5 mm。")
        self.assertTrue(any("formula" in error for error in errors))

    def test_style_reordering_is_rejected(self) -> None:
        source = "<style id='1'>A</style> and <style id='2'>B</style>"
        target = "<style id='2'>乙</style>和<style id='1'>甲</style>"
        self.assertTrue(any("style" in error for error in validate_translation(source, target)))

    def test_number_and_unit_loss_is_rejected(self) -> None:
        errors = validate_translation("Resolution is 0.25° and rainfall is 10 mm.", "分辨率和降水量如文中所示。")
        self.assertTrue(any("quantity" in error and "0.25 °" in error and "10 mm" in error for error in errors))

    def test_required_domain_term_is_enforced(self) -> None:
        source = "Gross primary productivity (GPP) was measured."
        bad = "测量了生态系统生产力（GPP）。"
        self.assertTrue(any("领域术语" in error for error in validate_translation(source, bad, self.domain)))

    def test_area_weighted_average_requires_the_area_weight(self) -> None:
        """TXx 的空间平均须保留面积权重，即使同句图号与区域缩写均正确。"""
        source = "We computed area-weighted averages of TXx across Central Europe (CEU, see Fig. {v0}."
        anchors = {"{v0}": "1)"}
        correct = "我们对中欧区域的 TXx 进行面积加权平均（CEU，见图 {v0}。"
        for bad in (
            "我们对中欧区域的 TXx 求平均（CEU，见图 {v0}。",
            "根据 TXx，我们计算了中欧区域（CEU，见图 {v0} 的插图。",
        ):
            errors = validate_translation(source, bad, self.domain, anchor_text=anchors)
            self.assertTrue(any("area-weighted average" in error and "面积加权平均" in error for error in errors))
        self.assertEqual(validate_translation(source, correct, self.domain, anchor_text=anchors), [])

    def test_valid_scientific_translation_passes(self) -> None:
        source = "Gross primary productivity (GPP) changed by 2.5% under {v1}."
        target = "总初级生产力（GPP）在{v1}条件下变化2.5%。"
        self.assertEqual(validate_translation(source, target, self.domain), [])

    def test_section_headings_are_not_treated_as_abbreviations(self) -> None:
        """论文结构标题不是必须原样保留的科学缩写。"""

        headings = (
            "ABSTRACT",
            "SUPPLEMENTARY MATERIALS",
            "FIGURE S1",
            "DATA AVAILABILITY STATEMENT",
            "RESULTS AND DISCUSSION",
            "COPULA-BASED SPATIO-TEMPORAL PATTERNS OF PRECIPITATION EXTREMES",
        )
        for heading in headings:
            with self.subTest(heading=heading):
                remaining = protected_counts(heading)["abbreviation"]
                # 图号 S1 是需要保留的真实标记；其余全大写普通栏目词可翻译。
                self.assertEqual(remaining, {"S1": 1} if heading == "FIGURE S1" else {})

    def test_numbered_uppercase_headings_allow_translation_of_ordinary_words(self) -> None:
        cases = (
            ("3) CRU TEMPERATURE DATA", "3) CRU气温数据", {"CRU": 1}),
            ("5) GRIDDED DATASET PROCESSING", "5) 格点数据集处理", {}),
            ("1) SOIL MOISTURE AND LATENT HEATING", "1) 土壤湿度与潜热加热", {}),
            ("2) PRECIPITATION FEEDBACK ON AIR\nTEMPERATURE", "2) 降水对气温的反馈", {}),
            ("1) ENERGY BUDGET TERMS", "1) 能量收支项", {}),
            ("2) AIR TEMPERATURE", "2) 气温", {}),
            ("4) GLEAM AND CERES-EBAF TEMPERATURE DATA", "4) GLEAM和CERES-EBAF气温数据",
             {"GLEAM": 1, "CERES-EBAF": 1}),
        )
        for source, target, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(protected_counts(source, domain=self.domain)["abbreviation"], expected)
                self.assertEqual(validate_translation(source, target, self.domain), [])
                self.assertIn("编号小节标题缺少中文译文", validate_translation(source, source, self.domain))

    def test_numbered_headings_still_require_scientific_identifiers_and_number(self) -> None:
        source = "3) CRU TEMPERATURE DATA"
        self.assertTrue(any("CRU" in error for error in validate_translation(source, "3) 气温数据", self.domain)))
        self.assertTrue(any("number" in error for error in validate_translation(source, "5) CRU气温数据", self.domain)))
        self.assertEqual(protected_counts("2) AIR AND ON PRODUCTS")["abbreviation"], {"AIR": 1, "ON": 1, "PRODUCTS": 1})
        self.assertEqual(protected_counts("4) GLEAM AIR-TEMPERATURE-1")["abbreviation"],
                         {"GLEAM": 1, "AIR-TEMPERATURE-1": 1})
        self.assertEqual(protected_counts("Outputs from the TEMPERATURE model")["abbreviation"], {"TEMPERATURE": 1})

    def test_geographic_abbreviations_may_be_naturally_translated(self) -> None:
        """国家名和明确的美国地址州码可译为中文，不要求重复英文表面形式。"""

        source = "Offices in the US, UK, and Denver, CO, USA were contacted."
        target = "研究联系了美国、英国以及美国科罗拉多州丹佛的办事处。"
        self.assertEqual(validate_translation(source, target), [])

    def test_scientific_co_and_dh_remain_protected(self) -> None:
        """地理地址例外不能放宽真实科学缩写。"""

        counts = protected_counts("CO concentration and DH events")
        self.assertEqual(counts["abbreviation"], {"CO": 1, "DH": 1})

    def test_stylized_journal_name_does_not_create_abbreviation(self) -> None:
        """艺术字大小写不能在普通单词内部制造虚假的缩写。"""

        self.assertEqual(
            protected_counts("SciEnTific REpoRTS")['abbreviation'],
            {},
        )

    def test_glossary_term_requires_word_boundaries(self) -> None:
        """匹配完整词，拒绝连接号前缀和普通单词后缀造成的误命中。"""

        self.assertFalse(
            source_term_is_present("high spatiotemporal resolution", "temporal resolution")
        )
        self.assertFalse(
            source_term_is_present("high spatio-temporal resolution", "temporal resolution")
        )
        self.assertFalse(
            source_term_is_present("soil moistureless conditions", "soil moisture")
        )
        self.assertEqual(
            validate_translation(
                "The data have high spatiotemporal resolution.",
                "该资料具有高时空分辨率。",
                self.domain,
            ),
            [],
        )

    def test_glossary_singular_still_matches_plural(self) -> None:
        """术语表单数词形继续约束原文中的复数形式。"""

        self.assertTrue(
            source_term_is_present("compound hot–dry events", "compound hot-dry event")
        )
        self.assertTrue(
            any(
                "领域术语" in error
                for error in validate_translation(
                    "Compound hot-dry events increased.",
                    "这些复合事件有所增加。",
                    self.domain,
                )
            )
        )

    def test_initials_and_accented_words_are_not_units(self) -> None:
        """姓名首字母和重音词内部的大写 M 不是米制单位。"""

        text = "M. Reichstein; Centre National de Recherches Météorologiques"
        self.assertEqual(protected_counts(text)["unit"], {})

    def test_scientific_units_remain_protected(self) -> None:
        """收窄误报后，常见科学单位仍按大小写精确保护。"""

        self.assertEqual(
            protected_counts("10 m, 5 mm, 300 K, 20 Pa, and 5 hPa")["unit"],
            {"m": 1, "mm": 1, "K": 1, "Pa": 1, "hPa": 1},
        )

    def test_event_year_in_prose_is_distinct_from_an_event_rate(self) -> None:
        cases = (
            ("The data show the event year of the 2003 drought.", "数据显示了2003年干旱事件的发生年份。", True),
            ("The event years were 2003 and 2018.", "事件发生年份为2003年与2018年。", True),
            ("The event years were 2003 and 2018.", "事件发生年份为2003年与2019年。", False),
            ("The unit is the event year⁻¹.", "单位为次/年。", True),
            ("The unit is the event year⁻¹.", "单位为次/日。", False),
            ("The rate was 2 event yr−1.", "发生率为2次/年。", True),
            ("The rate was 2 event yr−1.", "发生率为2次。", False),
            ("The unit is the event·year.", "单位为次·年。", True),
            ("The unit is the event·year.", "单位为年。", False),
        )
        for source, target, accepted in cases:
            with self.subTest(source=source, target=target):
                self.assertEqual(not validate_translation(source, target, self.domain), accepted)

    def test_multi_year_events_do_not_require_or_justify_a_unit_annotation(self) -> None:
        source = "The first{v0} 2 years were wetter. The droughts progressed into multi-year events."
        anchors = {"{v0}": " ∼"}
        target = "前{v0} 2年更湿润。干旱后来发展为多年事件。"
        self.assertEqual(validate_translation(source, target, self.domain, anchor_text=anchors), [])
        for annotation in ("(event yr)", "（event yr）"):
            with self.subTest(annotation=annotation):
                errors = validate_translation(source, target.replace("2年", "2年" + annotation),
                                              self.domain, anchor_text=anchors)
                self.assertEqual(len(errors), 1)
                self.assertTrue(errors[0].startswith("quantity "))
        self.assertEqual(validate_translation("It was a multi‑year event.", "这是一次多年事件。"), [])

    def test_product_or_rate_alongside_multi_year_events_keeps_its_units(self) -> None:
        source = "The unit for multi-year events is event·year."
        self.assertEqual(validate_translation(source, "多年事件的单位（event yr）。"), [])
        self.assertTrue(validate_translation(source, "多年事件的单位为年。"))
        amount = "The total for multi-year events was 2 event·years."
        self.assertEqual(validate_translation(amount, "多年事件合计2次·年（event yr）。"), [])
        rate = "The frequency of multi-year events was 2 events yr−1."
        self.assertEqual(validate_translation(rate, "多年事件的频率为2次/年。"), [])
        self.assertTrue(validate_translation(rate, "多年事件的频率为2次/日。"))

    def test_hyphenated_decade_keeps_year_without_false_negative_sign(self) -> None:
        """mid-1960s 应保护年代 1960，但连字符不是负号。"""

        source = "Compound events increased in the mid-1960s."
        target = "复合事件在20世纪60年代（1960年代中期）有所增加。"
        self.assertEqual(protected_counts(source)["number"], {"1960": 1})
        self.assertEqual(validate_translation(source, target), [])

    def test_citation_numbers_attached_to_english_and_chinese_are_equivalent(self) -> None:
        """英文论文引文号常紧贴单词，中文译文也可紧贴汉字。"""

        source = "Vegetation productivity3,17,18 follows earlier studies24,25."
        target = "植被生产力3,17,18与早期研究24,25的结果一致。"
        self.assertEqual(
            protected_counts(source)["number"],
            protected_counts(target)["number"],
        )
        self.assertEqual(validate_translation(source, target), [])

    def test_chinese_text_after_url_and_doi_is_not_part_of_identifier(self) -> None:
        """中文可直接承接网址，但不能因此把中文后缀误识别为 URL 或 DOI。"""

        source = "Data are available at https://doi.org/10.5281/zenodo.10878698."
        target = "数据可从https://doi.org/10.5281/zenodo.10878698获取。"
        self.assertEqual(validate_translation(source, target), [])

    def test_pdf_line_break_inside_doi_url_is_ignored(self) -> None:
        """doi.org 与 DOI 之间的版面空格不改变链接身份。"""

        source = "Available at https://doi.org/ 10.5281/zenodo.10878698."
        target = "可在https://doi.org/10.5281/zenodo.10878698获取。"
        self.assertEqual(validate_translation(source, target), [])

    def test_pdf_line_break_after_hyphen_does_not_change_abbreviation(self) -> None:
        """版面断行空格可消除，但缩写本身仍必须完整保留。"""

        source = "HDI- MSDI and SSP5- 8.5"
        target = "HDI-MSDI和SSP5-8.5"
        self.assertEqual(validate_translation(source, target), [])

    def test_pdf_word_fusion_before_abbreviation_is_ignored(self) -> None:
        """正文词与大写缩写粘连时，缩写身份仍按可见排版含义核对。"""

        self.assertEqual(
            validate_translation("andHDI- MSDI", "以及HDI-MSDI"),
            [],
        )

    def test_atomic_jsonl_and_file_closure(self) -> None:
        source = "Soil moisture was 10 mm."
        sid = segment_id(source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            write_jsonl_atomic(segments, [{"id": sid, "source": source}])
            write_jsonl_atomic(
                translations,
                [{"id": sid, "source": source, "target": "土壤湿度为10 mm。"}],
            )
            validate_translation_files(segments, translations, self.domain)
            self.assertFalse((root / "translations.jsonl.tmp").exists())

    def test_duplicate_translation_id_is_rejected(self) -> None:
        source = "Soil moisture was 10 mm."
        sid = segment_id(source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments = root / "segments.jsonl"
            translations = root / "translations.jsonl"
            segments.write_text(json.dumps({"id": sid, "source": source}) + "\n", encoding="utf-8")
            row = json.dumps({"id": sid, "source": source, "target": "土壤湿度为10 mm。"}, ensure_ascii=False)
            translations.write_text(row + "\n" + row + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "重复 ID"):
                validate_translation_files(segments, translations, self.domain)


if __name__ == "__main__":
    unittest.main()


    def test_common_cross_discipline_uppercase_headings_are_translatable(self):
        self.assertEqual(
            validate_translation("ABLATION STUDY AND RELATED WORK", "消融研究与相关工作"),
            [],
        )
        self.assertEqual(
            validate_translation("ETHICS STATEMENT AND LIMITATIONS", "伦理声明与局限性"),
            [],
        )
        # Real scientific acronyms in uppercase headings remain strictly protected.
        errors = validate_translation("COMPARISON OF BERT AND GLUE BASELINES", "基线对比")
        self.assertTrue(any("BERT" in err and "GLUE" in err for err in errors))
