"""用同句并列年份区分事件日期和计数，验证请求、旧缓存和量值保护边界。"""
import json
import unittest

from paperlocale.contracts import scientific_quantities, validate_translation
from paperlocale.domains import load_domain_pack
from paperlocale.providers.base import Segment, TranslationContext, build_prompt
from paperlocale.quantities import find_quantities


SOURCE = "The 2018–2019 events extended further north, and 2020 and 2022 also affected the coast."
TARGET = "2018–2019年的事件向北扩展，2020年和2022年也波及沿海。"


class CalendarEventRangeTests(unittest.TestCase):
    def test_dates_accept_natural_chinese_and_existing_compact_cache(self):
        for wording in ("2018–2019年的事件", "2018年至2019年间发生的事件", "2018–2019事件",
                        "2018年和2019年的事件", "2018至2019年出现的低NDVI事件"):
            with self.subTest(wording=wording):
                self.assertEqual(validate_translation(SOURCE, TARGET.replace("2018–2019年的事件", wording)), [])

    def test_event_years_remain_bound_to_their_object(self):
        for wrong in ("2018–2019次事件", "2018–2019个事件", "2018–2019事件/年", "每年2018–2019事件",
                      "2018至2020年的事件", "2019至2018年的事件", "这些事件"):
            with self.subTest(wrong=wrong):
                errors = validate_translation(SOURCE, TARGET.replace("2018–2019年的事件", wrong))
                self.assertTrue(errors)
                self.assertTrue(all(e.startswith("quantity ") for e in errors), errors)
        # 按自然年份并列只覆盖两年；更长的范围不能删去中间年份。
        self.assertTrue(validate_translation(SOURCE.replace("2019", "2021"), TARGET.replace("–2019", "年和2021")))

    def test_true_counts_rates_durations_and_length_keep_units(self):
        for text, signature in (
            ("We recorded 2018–2019 events.", "2018–2019 event"),
            ("The 2018–2019 events recorded in the region were analyzed.", "2018–2019 event"),
            ("The 2018–2019 events per year reached the area.", "2018–2019 event yr^-1"),
            ("The range was 2018–2019 mm.", "2018–2019 mm"),
            ("The interval lasted 2018–2019 years.", "2018–2019 yr"),
        ):
            with self.subTest(text=text):
                self.assertEqual([q.signature for q in scientific_quantities(text)], [signature])
                self.assertTrue(validate_translation(text, "2018至2019年的事件。"))
        self.assertEqual(validate_translation("There were 2018–2019 events per year.",
                                              "每年2018–2019次事件。"), [])

    def test_date_and_true_count_remain_distinct_in_one_segment(self):
        counted = " We recorded 2018–2019 events."
        self.assertEqual(validate_translation(SOURCE + counted, TARGET + "共记录2018–2019次事件。"), [])
        self.assertEqual(validate_translation(SOURCE + counted, "共记录2018–2019事件。" + TARGET), [])
        self.assertTrue(validate_translation(SOURCE + counted, TARGET + "记录了2018–2019年的事件。"))
        self.assertTrue(validate_translation(SOURCE + " We recorded 12–14 events.",
                        TARGET.replace("2018–2019年的", "12–14年的") + "共记录2018–2019次事件。"))

    def test_layout_plan_keeps_original_quantity_but_both_prompts_convey_date(self):
        # 同一源文件可沿用已冻结的版面计划；只改变面向翻译的语义约束。
        self.assertEqual([q.signature for q in find_quantities(SOURCE)], ["2018–2019 event"])
        self.assertEqual(scientific_quantities(SOURCE), [])
        domain = load_domain_pack("atmospheric-science")
        for feedback in ({}, {"x": ("错误译文", ("quantity 日期范围",))}):
            prompt = build_prompt([Segment("x", SOURCE + " The count was 7 events.")],
                                  TranslationContext("en", "zh-CN", domain, repair_feedback=feedback))
            payload = json.loads(prompt.splitlines()[-1])[0]
            self.assertEqual(payload["event_calendar_years"], ["2018–2019"])
            self.assertEqual([q["signature"] for q in payload["scientific_quantities"]], ["7 event"])
