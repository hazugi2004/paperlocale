"""数值—单位配对回归同时服务GPT/Qwen；不请求网络或改变模型协议。"""
import unittest
from paperlocale.contracts import (protected_counts, validate_translation, scientific_quantities,
                                   unresolved_statistical_denominator)
from paperlocale.domains import load_domain_pack
from paperlocale.quantities import find_quantities, standalone_units
from paperlocale.providers.base import Segment, TranslationContext
from paperlocale.providers.codex_local import _keyed_request

class QuantityTests(unittest.TestCase):
    def test_return_period_event_is_not_year_times_event(self):
        for source, target in [
            ('a 100-year event', '100年一遇事件'),
            ('20-year events become 8-year events', '20年一遇事件变为8年一遇事件'),
            ('20- and 50-year events', '20年和50年一遇事件'),
        ]:
            with self.subTest(source=source):
                self.assertEqual(validate_translation(source, target), [])
        for source, target in [
            ('a 100-year event', '50年一遇事件'),
            ('a 100-year event', '100次事件'),
            ('100 events per year', '100年一遇事件'),
            ('100 year·event', '100年'),
        ]:
            with self.subTest(source=source):
                self.assertTrue(validate_translation(source, target))

    def test_natural_aliases_and_compound_notation(self):
        for source, target in [
            ('50 km', '50千米'), ('10 m', '10米'), ('500 hPa', '500百帕'),
            ('20 °C', '20摄氏度'), ('5 m s−1', '5米/秒'),
            ('3.2 mm d−1', '3.2毫米/天'), ('18.5 kg m−2', '18.5千克/平方米'),
            ('250 W m−2', '250瓦/平方米'), ('12 μmol m−2 s−1', '12 µmol/m²/s'),
            ('2 Pg C yr−1', '2 PgC/year'), ('10 gC m−2 yr−1', '10 g C/m²/year'),
            ('2 km²', '2平方公里'), ('5 m3', '5立方米'), ('5 m³', '5 m^3'),
            ('850-hPa', '850百帕'), ('2-m temperature', '2米温度'),
            ('0–10 cm', '0-10厘米'), ('0.25° × 0.25°', '0.25度 × 0.25度'),
            ('400 ppm', '400 ppm'), ('10−6 K−1', '10−6 K−1'),
            ('2 µmol CO2 m−2 s−1', '2 μmol CO2/m²/s'),
        ]:
            with self.subTest(source=source, target=target):
                self.assertTrue(scientific_quantities(source))
                self.assertEqual(validate_translation(source,target), [])

    def test_dotted_initials_do_not_require_kelvin_in_prompt_or_contract(self):
        source = 'The U.K. program and D. K. supported this work.'
        target = '英国计划和D. K.为该研究提供支持。'
        self.assertEqual(validate_translation(source, target), [])
        self.assertEqual(protected_counts(source)['unit']['K'], 0)
        self.assertEqual(standalone_units(source, exclude_dotted_initials=True), [])
        self.assertEqual([label for _, _, label in standalone_units(source)], ['K', 'K'])

    def test_dotted_initials_cannot_replace_genuine_kelvin(self):
        source = 'A grant from the U.K. covered the experiment: ΔT (K), 1 K and K−1.'
        correct = '英国资助实验：ΔT（开尔文），1开尔文和K−1。'
        self.assertEqual(validate_translation(source, correct), [])
        for old, new, category in (
            ('（开尔文）', '（D. K.）', 'unit'),
            ('1开尔文', '1摄氏度', 'quantity'),
            ('K−1', '次', 'unit'),
        ):
            with self.subTest(old=old):
                errors = validate_translation(source, correct.replace(old, new))
                self.assertTrue(any(error.startswith(category + ' ') for error in errors), errors)

    def test_kelvin_after_statement_ending_in_si_unit_is_not_an_initial(self):
        source = 'Power is 1 W. K.'
        self.assertEqual(protected_counts(source)['unit']['K'], 1)
        self.assertEqual([q.signature for q in scientific_quantities(source)], ['1 W'])
        self.assertEqual(validate_translation(source, '功率为1瓦。K。'), [])
        self.assertTrue(any(error.startswith('unit ')
                            for error in validate_translation(source, '功率为1瓦。')))

    def test_omission_wrong_scale_temperature_and_binding_fail(self):
        for source,target in [('50 km','50'), ('500 hPa','500 Pa'), ('10 km','10 m'),
            ('20 °C','20 K'), ('5 m s−1','5 m'), ('10 m and 50 km','10 km和50 m'),
            ('10 km and 10 km','10 km'), ('5 m²','5 m³'), ('50 km','50000 m')]:
            with self.subTest(source=source,target=target):
                self.assertTrue(any('quantity' in error for error in validate_translation(source,target)))

    def test_words_identifiers_and_decades_do_not_become_quantities(self):
        for text in ['models 12 measurements', 'mid-1960s', 'GLDAS-2.0 data',
                     'https://example.test/50km', '{v50}', 'Météorologiques']:
            self.assertEqual(scientific_quantities(text), [], text)
        self.assertEqual(validate_translation('mid-1960s', '1960年代中期'), [])
        self.assertEqual(validate_translation('15°N', '北纬15度'), [])

    def test_standalone_decades_accept_exact_natural_chinese_years(self):
        source = "These events occurred during the past 2 decades, including in 2018."
        for duration in ("20年", "二十年", "2个十年", "两个十年"):
            with self.subTest(duration=duration):
                self.assertEqual(validate_translation(source, f"过去{duration}发生过这些事件，包括2018年。"), [])
        for duration in ("2 decades", "20 years", "2十年", "2年", "200年", "几十年", "二十", "二十年代"):
            with self.subTest(duration=duration):
                self.assertTrue(any(error.startswith("quantity ") for error in
                                    validate_translation(source, f"过去{duration}发生过这些事件，包括2018年。")))
        self.assertEqual(validate_translation("A 2-decade record.", "为期20年的记录。"), [])
        self.assertEqual(validate_translation("Over 1–2 decades.", "持续10–20年。"), [])

    def test_decadal_rate_and_calendar_labels_keep_existing_rules(self):
        source = "The rate was 2.77 events decade−1."
        self.assertEqual(validate_translation(source, "频率为每十年2.77次事件。"), [])
        self.assertTrue(validate_translation(source, "频率为每年2.77次事件。"))
        self.assertEqual(validate_translation(
            "The record covered 2 decades. " + source, "序列覆盖二十年，频率为每十年2.77次事件。"), [])
        self.assertTrue(validate_translation("The record covered 20 years.", "序列覆盖2 decades。"))
        self.assertEqual(validate_translation("The event occurred in the 1980s.", "事件发生于1980年代。"), [])

    def test_chinese_year_before_gwp_keeps_quantity_and_unit_boundaries(self):
        source = 'A 100-year GWP was a reasonable approximation.'
        target = '100年GWP在提出时是一种合理的近似。'
        quantity, = scientific_quantities(target)
        self.assertEqual((target[quantity.start:quantity.end], quantity.signature), ('100年', '100 yr'))
        self.assertEqual(validate_translation(source, target), [])
        for changed in ('20年GWP', '100天GWP', '100 GWP'):
            with self.subTest(changed=changed):
                self.assertTrue(any(error.startswith('quantity ') for error in validate_translation(source, changed)))
        for text in ('100年GWP2', '100年GWP_rate', '100年GWP₂', '100年GWPé', '100年^1GWP',
                     '100 yearGWP', '100yrGWP', '100mGWP', '100米m'):
            with self.subTest(text=text):
                self.assertEqual(scientific_quantities(text), [])
        compound, = scientific_quantities('100米·m')
        self.assertEqual(compound.signature, '100 m^2')

    def test_standalone_units_allow_aliases_but_not_lost_factors(self):
        self.assertEqual(validate_translation('km','千米'), [])
        self.assertEqual(validate_translation('m/s','米/秒'), [])
        self.assertTrue(validate_translation('m s−1','m'))

    def test_gas_exchange_meter_is_an_instrument_not_a_length_unit(self):
        source = 'We used a gas-exchange meter. The irradiance was 1200 mmol photons m {v0}.'
        target = '使用气体交换仪测量。辐照度为1200 mmol photons m {v0}。'
        self.assertEqual(validate_translation(source, target, anchor_text={'{v0}': '−2 s−1'}), [])
        self.assertTrue(validate_translation(source, target.replace(' m ', ' ')))
        self.assertEqual(validate_translation('The sensor is 10 meters away.', '传感器距此10米。'), [])
        self.assertTrue(validate_translation('The sensor is 10 meters away.', '传感器距此10。'))

    def test_leaf_area_meter_and_square_metre_remain_distinct(self):
        source = 'We used a leaf area meter with 1-mm increments. Buds were counted per square metre.'
        correct = '我们使用刻度间隔为1毫米的叶面积仪。按每平方米计数芽。'
        self.assertEqual(validate_translation(source, correct), [])
        self.assertTrue(validate_translation(source, correct.replace('平方米', '米')))
        self.assertTrue(validate_translation(source, correct.replace('1毫米', '1米')))

    def test_mass_flow_meter_does_not_mask_length_units(self):
        target = '各样地相距不超过1米，并用质量流量计核实流量。'
        for instrument in ('mass flow meter', 'mass flow meters', 'mass-flow meter', 'mass\nflow meter'):
            with self.subTest(instrument=instrument):
                source = f'The plots were within 1 m of each other; we confirmed the flow rate with {instrument}.'
                self.assertEqual(validate_translation(source, target), [])
                self.assertTrue(validate_translation(source, target.replace('1米', '1')))
        self.assertTrue(validate_translation('The count is per meter.', '计算数量。'))
        self.assertTrue(validate_translation('The surface area is 1 square meter.', '面积为1米。'))

    def test_seconds_per_period_accepts_chinese_denominator_prefix(self):
        source = 'After 2 days, {v0} is the number of seconds per year and {v1} is the number of seconds per day.'
        target = '2天后，{v0}为每年的秒数，{v1}为每天的秒数。'
        self.assertEqual(validate_translation(source, target), [])
        self.assertEqual(validate_translation(source, target.replace('每天的秒数', '每日秒数')), [])
        for expression, replacement in (
            ('每年的秒数', '每天的秒数'),
            ('每天的秒数', '秒数'),
            ('每年的秒数', '每年的分钟数'),
        ):
            with self.subTest(replacement=replacement):
                errors = validate_translation(source, target.replace(expression, replacement))
                self.assertTrue(any(error.startswith('unit ') for error in errors))
        errors = validate_translation(source, target.replace('2天后', '3天后'))
        self.assertTrue(any(error.startswith('quantity ') for error in errors))

    def test_year_named_plural_events_require_geographic_context(self):
        source = 'such as the 1976 events of the Am region.'
        self.assertEqual(validate_translation(source, '例如Am地区1976年的事件。'), [])
        self.assertTrue(validate_translation(source, '例如Am地区的事件。'))
        self.assertTrue(find_quantities('The 1976 events were counted.'))
        self.assertTrue(find_quantities('1976 events yr−1'))
        self.assertEqual(validate_translation('in the 1995 and 1998 events', '在1995年和1998年的事件中'), [])
        self.assertTrue(find_quantities('We counted 1995 and 1998 events.'))
        self.assertTrue(find_quantities('the 1995 and 1998 events yr−1'))

    def test_calendar_event_and_ordinal_are_not_units(self):
        source = 'The 2019 event was long-lasting. The second event lasted longer.'
        self.assertEqual(scientific_quantities(source), [])
        self.assertEqual(validate_translation(source,
                         '2019年的事件持续较久。第二次事件持续时间更长。'), [])
        # 放行普通语义不能丢失年份；显式次数、频率、秒及乘积仍严格保护。
        self.assertTrue(validate_translation(source,
                        '2020年的事件持续较久。第二次事件持续时间更长。'))
        for text in ('2019 events', '2 event', '2019 event yr−1', '5 seconds'):
            with self.subTest(text=text):
                self.assertTrue(scientific_quantities(text))
                self.assertTrue(validate_translation(text, '发生了事件。'))
        self.assertEqual(validate_translation('2 events', '2次事件'), [])
        self.assertEqual(validate_translation('5 seconds', '5秒'), [])
        self.assertTrue(validate_translation('second·event', '事件'))
        self.assertTrue(validate_translation('event s−1', '事件'))

    def test_chinese_event_frequency_keeps_per_year(self):
        self.assertEqual(validate_translation('less than one event per year', '每年不到1个事件/年'), [])
        self.assertEqual(validate_translation('less than one event per year', '平均每年不到1次事件'), [])
        self.assertEqual(validate_translation('2 events per year', '每年2次事件'), [])
        self.assertTrue(validate_translation('2 events per year', '每年3次事件'))
        self.assertTrue(validate_translation('2 events per year', '每天2次事件'))
        self.assertTrue(validate_translation('event per year', '事件'))
        self.assertTrue(validate_translation('2 events/year', '2个事件/天'))

    def test_second_year_is_an_ordinal_after_its(self):
        source = 'We recorded growth after 1 year and again in its second year.'
        target = '我们在1年后记录生长情况，并在第二年再次记录。'
        self.assertEqual(validate_translation(source, target), [])
        self.assertTrue(validate_translation(source, target.replace('1年', '2年')))
        self.assertTrue(validate_translation('The unit is second·year.', '单位是年。'))

    def test_alternating_observation_days_do_not_introduce_a_unit_product(self):
        self.assertEqual(validate_translation(
            'We conducted one campaign every second day, with two rounds per day.',
            '每隔一天开展一次集中观测，观测日进行两轮测量。'), [])
        self.assertTrue(validate_translation('The unit is second·day.', '单位是天。'))
        self.assertTrue(validate_translation('Each measurement lasted 90 s.', '每次测量持续90天。'))

    def test_wet_day_hour_alternatives_are_not_a_divided_unit(self):
        self.assertEqual(validate_translation(
            'All-day/hour percentiles differ from wet-day/hour percentiles.',
            '全日/全小时百分位数与湿日/湿小时百分位数不同。'), [])
        self.assertTrue(validate_translation('The rate is 2 day/hour.', '速率为2天。'))
        self.assertTrue(validate_translation('day/hour', 'day'))

    def test_days_per_event_occurring_summer_keep_the_whole_denominator(self):
        source = 'The mean is 10.43 days per event-occurring summer and the maximum is 7.73 days (Fig. 3d–i).'
        quantities = scientific_quantities(source)
        self.assertEqual(
            [(source[q.start:q.end], q.signature) for q in quantities],
            [('10.43 days per event-occurring summer', '10.43 d / event-occurring summer'),
             ('7.73 days', '7.73 d')],
        )
        # 旧版面计划继续使用原字形扫描。这里的统计限定语只参与翻译与内容校验。
        self.assertEqual(find_quantities(source)[0].signature, '10.43 d event^-1')
        for good in ('平均值为10.43天/发生事件的夏季', '每个发生过事件的夏季平均 10.43 天',
                     '每个有事件发生的夏季平均 10.43 天', '在发生过事件的夏季中，平均为10.43天'):
            with self.subTest(good=good):
                self.assertEqual(validate_translation(source, good + '，最大值为7.73天（图3d–i）。'), [])
        for bad in ('每个夏季平均10.43天', '每个未发生过事件的夏季平均10.43天',
                    '10.43天/发生过事件的夏季以外', '10.43天/次事件',
                    '每次事件平均10.43天', '每个发生过事件的夏季平均11.43天',
                    '每个发生过事件的夏季平均10.43小时', '每个发生过事件的夏季平均7.73天'):
            with self.subTest(bad=bad):
                self.assertTrue(validate_translation(source, bad + '，最大值为7.73天（图3d–i）。'))
        self.assertEqual(validate_translation('10.43 days per event', '每次事件平均10.43天'), [])
        self.assertEqual(validate_translation('10.43 days event−1', '10.43天/每次事件'), [])
        self.assertEqual(validate_translation('10.43 days per event', '10.43天/次事件'), [])
        self.assertTrue(validate_translation('10.43 days per event', '10.43天'))

    def test_unrecognized_denominator_requires_exact_scoped_confirmation(self):
        source = '10.43 days per event-contributing month'
        target = '10.43天/有事件贡献的月份'
        phrase = 'event-contributing month'
        self.assertEqual(unresolved_statistical_denominator(source), phrase)
        self.assertTrue(validate_translation(source, target)[0].startswith('quantity_review '))
        self.assertEqual(validate_translation(source, target, confirmed_denominator=phrase), [])
        self.assertEqual(validate_translation(source, '统计平均为10.43天/event-contributing month'), [])
        for bad in ('10.43天', '11.43天/有事件贡献的月份', '10.43小时/有事件贡献的月份',
                    '10.43天/次事件', '每次事件平均10.43天', '10.43天/每次事件',
                    '10.43天/event-contributing year'):
            with self.subTest(bad=bad):
                self.assertTrue(validate_translation(source, bad, confirmed_denominator=phrase))
        self.assertTrue(validate_translation(source, target, confirmed_denominator='other'))
        self.assertIsNone(unresolved_statistical_denominator(source + ' or ' + source))
        self.assertTrue(validate_translation(source + ' or ' + source, target + '或' + target,
                                             confirmed_denominator=phrase))

    def test_figure_suffix_is_not_a_quantity(self):
        self.assertEqual([q.signature for q in scientific_quantities('Fig. 3d–i depicts the 3 d trend.')], ['3 d'])
        self.assertEqual(validate_translation('Fig. 3d–i shows the trends.', '图3d–i展示了变化趋势。'), [])
        self.assertTrue(validate_translation('Fig. 3d–i shows the trends.', '图4d–i展示了变化趋势。'))

    def test_numbered_figure_lists_keep_panels_and_true_quantities(self):
        source = 'Changes (Figures 9d and 9h) covered 9 d and 9 h using 9 g at 4.5%.'
        target = '变化（图 9d 和图 9h）覆盖 9 天及 9 小时，样品为 9 克，占 4.5%。'
        self.assertEqual([q.signature for q in scientific_quantities(source)], ['9 d', '9 h', '9 g', '4.5 %'])
        self.assertEqual(validate_translation(source, target), [])
        for removed, replaced, category in [('图 9h', '图 9g', 'figure_panel'), ('图 9h', '图 9', 'figure_panel'),
                                             ('图 9h', '', 'figure_panel'), ('9 天', '9 小时', 'quantity'),
                                             ('9 小时', '9 天', 'quantity'), ('9 克', '9 千克', 'quantity'),
                                             ('4.5%', '4.7%', 'quantity')]:
            with self.subTest(removed=removed, replaced=replaced):
                self.assertTrue(any(e.startswith(category + ' ')
                                    for e in validate_translation(source, target.replace(removed, replaced))))
        # 版面身份继续使用旧物理量提取路径，兼容已有版面计划和锚点。
        self.assertEqual([q.signature for q in find_quantities('Figures 9d and 9h')], ['9 d', '9 h'])

    def test_figure_range_and_shorthand_keep_numbers_separate(self):
        examples = [
            ('Figs. 10d, f, h show spectral bands.', '图10d、图10f和图10h展示光谱波段。'),
            ('FIGS. 10d, f and h show spectral bands.', '图10d、f和h展示光谱波段。'),
            ('Figures S12b and S12f show the range.', '补充图S12b和S12f展示范围。'),
            ('Figures 7a–7d show the sites.', '图7a至图7d展示站点。'),
            ('Figures 7a–7d show the sites.', '图7a–d展示站点。'),
            ('Figure 3 and Figures 7a and 7d show 9 h.', '图3与图7a和图7d展示9小时。'),
        ]
        for source, target in examples:
            with self.subTest(source=source, target=target):
                self.assertEqual(validate_translation(source, target), [])
        self.assertEqual([q.signature for q in scientific_quantities('Figures 9d and 9 h later')], ['9 h'])
        self.assertEqual([q.signature for q in scientific_quantities('Figure 9d and 9h later')], ['9 h'])
        self.assertTrue(any(e.startswith('figure_panel ') for e in validate_translation(
            'Figures 7a–7d show the sites.', '图7a及图7d展示站点。')))
        self.assertTrue(any(e.startswith('figure_panel ') for e in validate_translation(
            'Figures 7a and 7d are compared; Figure 7d is marked.', '图7a与图7d进行了比较。')))
        self.assertTrue(any(e.startswith('number ') for e in validate_translation(
            'Figures 7a and 7d show 7 categories.', '图7a和图7d显示了不同类别。')))
        self.assertTrue(any(e.startswith('number ') for e in validate_translation(
            'Figure 3 and Figure 7a show the sites.', '图7a展示了站点。')))

    def test_numbered_panel_parentheses_are_equivalent(self):
        for source, target in [
            ('Fig. 3d shows the measurements.', '图3(d)展示了实测量。'),
            ('Figure 3(d) shows the measurements.', '图3d展示了实测量。'),
            ('Figures 3d–3f show the measurements.', '图3 （d）至（f）展示了实测量。'),
            ('Figs. 3(d) and 3(h) show 9 d and 9 h.', '图3d和图3（h）展示了9天与9小时。'),
        ]:
            with self.subTest(source=source, target=target):
                self.assertEqual(validate_translation(source, target), [])
        self.assertEqual([q.signature for q in scientific_quantities('Figure 3(d) shows 9 d and 9 h.')], ['9 d', '9 h'])
        self.assertTrue(any(e.startswith('figure_panel ') for e in validate_translation(
            'Figure 3d shows the measurements.', '图3（h）展示了实测量。')))
        for damaged in ('图3（d）展示了重建值。', '图3（d）展示了9小时的重建值。'):
            self.assertTrue(any(e.startswith('quantity ') for e in validate_translation(
                'Figure 3(d) shows 9 d of reconstructed values.', damaged)))

    def test_spaced_chinese_panels_keep_real_quantities_separate(self):
        source = 'Figures 7d and 7f show measurements taken over 7 d and 9 h.'
        target = '图7 d和图7f给出了持续7 d和9 h的测量结果。'
        self.assertEqual(validate_translation(source, target), [])
        cases = (
            ('图7 d', '图7 c', 'figure_panel'),
            ('图7 d', '图7 day', 'figure_panel'),
            ('持续7 d和9 h', '持续9 h', 'quantity'),
            ('持续7 d和9 h', '持续7 d', 'quantity'),
        )
        for old, new, category in cases:
            with self.subTest(old=old, new=new):
                self.assertTrue(any(e.startswith(category + ' ')
                                    for e in validate_translation(source, target.replace(old, new))))

        # 同一个 7 既是分图号又是时长。“与”之后的无标签项仍是量值。
        source = 'See Figure 3 and 7 d of measurements in Figure 7d.'
        target = '见图3 与 7 d的测量结果（图7 d）。'
        self.assertEqual(validate_translation(source, target), [])
        self.assertTrue(any(e.startswith('quantity ') for e in validate_translation(
            source, target.replace('与 7 d', '与 7 h'))))

    def test_gpt_prompt_has_joint_constraints_without_changing_key_schema(self):
        context=TranslationContext('en','zh-CN',load_domain_pack('atmospheric-science'))
        prompt,schema=_keyed_request([Segment('original-hash','Measure 500 hPa and 50 km.')],context)
        self.assertIn('scientific_quantities',prompt)
        self.assertIn('500 hPa',prompt)
        self.assertEqual(schema['properties']['translations']['required'],['s1'])
        self.assertNotIn('original-hash',prompt)
        self.assertIn("2 decades 译为 20 年或二十年", prompt)

    def test_gpt_prompt_preserves_the_complete_statistical_phrase(self):
        context = TranslationContext('en', 'zh-CN', load_domain_pack('atmospheric-science'))
        phrase = '10.43 days per event-occurring summer'
        prompt, _schema = _keyed_request([Segment('s1', phrase)], context)
        self.assertIn('"source": "' + phrase + '"', prompt)
        self.assertIn('"signature": "10.43 d / event-occurring summer"', prompt)
        self.assertNotIn('10.43 d event^-1', prompt)

    def test_layout_split_decimals_and_math_variables_remain_literal(self):
        from paperlocale.contracts import scientific_literal_spans
        for source in ['{v1}.12', '0.{v1}.0', '{v1}.{v2}-0.8',
                       'P(SPEI {v1}spei, STI {v2}sti) {v3}P(SPEI {v4}spei)']:
            self.assertEqual(scientific_literal_spans(source), [(0,len(source))])
            self.assertEqual(validate_translation(source,source), [])
            bad=source.replace('.', '。').replace('spei','斯佩伊')
            self.assertTrue(any('scientific_literal' in e for e in validate_translation(source,bad)))
        self.assertEqual(scientific_literal_spans('We use spei and {v1}.'), [])

    def test_qwen_math_only_is_preserved_without_remote_translation(self):
        from unittest.mock import patch
        from paperlocale.providers.qwen_mt import QwenMTProvider
        context=TranslationContext('en','zh-CN',load_domain_pack('atmospheric-science'))
        provider=QwenMTProvider(base_url='https://example.test/v1',api_key='test-key',model='qwen-mt-plus')
        with patch('urllib.request.urlopen') as request:
            for source in ['{v1}.12','0.{v1}.0','P(SPEI {v1}spei)']:
                result=provider.translate([Segment('s1',source)],context)
                self.assertEqual(result[0].target,source)
            request.assert_not_called()


    def test_apostrophe_dotted_abbreviation_and_prose_percent_are_not_standalone_units(self):
        from paperlocale.quantities import standalone_units

        self.assertEqual(standalone_units("I'm ready at 9:00 a.m. and I’m back at 5:00 p.m."), [])
        self.assertEqual(standalone_units("Error is expressed in percent."), [])
        # Genuine standalone units and numeric percentages remain protected.
        self.assertTrue(standalone_units("Length in m and time in s."))
        self.assertTrue(find_quantities("Accuracy reached 90 percent."))
