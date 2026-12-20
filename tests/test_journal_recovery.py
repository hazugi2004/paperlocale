"""新入口的真实边界回归：边栏不是正文、旧计划兼容、失败后原子回退及原文保留。"""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch
import pymupdf as fitz
from paperlocale.source_layout import extract_layout, save_json, load_plan, digest
from paperlocale.journals import identify_journal
from paperlocale.diagnostics import LocatedError, record_error, unit_location
from paperlocale.repair_choices import apply_choice, interactive_run, preservation_skip_blocks
from paperlocale.workflow import initialize_run, load_manifest, save_manifest
from paperlocale.preserved_workflow import run_preserved
from paperlocale.providers import TranslationProvider, Translation
from paperlocale.domains import load_domain_pack


class JournalRecoveryTests(unittest.TestCase):
    def test_ams_author_affiliations_require_matching_native_letter_markers(self):
        from paperlocale.journals import ams_author_frontmatter

        def span(text, baseline, size, font='Times-R'):
            return dict(chars=[dict(c=ch) for ch in text], origin=(0, baseline), size=size, font=font, flags=4)

        def line(y, *spans):
            return dict(bbox=(80, y-8, 520, y+2), dir=(1, 0), spans=list(spans))

        def recognized(lines):
            return ams_author_frontmatter([{'lines': lines}], fitz.Rect(0, 0, 600, 800))

        title = line(120, span('An example scientific title', 120, 15))
        authors = [
            line(147, span('ELI BECK,', 147, 10), span('a,b', 143, 7), span(' ANA KAY', 147, 10),
                 span('c', 143, 7)),
            line(158, span('JULES QUINN', 158, 10), span('b', 154, 7)),
        ]
        offices = [
            line(y, span(label, y, 5.6), span(address, y, 8, 'Times-I'))
            for y, label, address in [(171, 'a', ' Field Station, Gotham'),
                                       (181, 'b', ' Faculty of Arts, Bay City'),
                                       (191, 'c', ' West Observatory, Coast Town')]
        ]
        footer_date = line(228, span('(Manuscript received 30 May 2017, in ﬁnal form 8 June 2017)', 228, 8))
        abstract = line(250, span('ABSTRACT', 250, 8))
        after = line(261, span('d', 261, 5.6), span(' Experimental scale, site A', 261, 8, 'Times-I'))
        marked = recognized([title, *authors, *offices, footer_date, abstract, after])
        self.assertEqual(set(marked), {item['bbox'] for item in [*authors, *offices, footer_date]})
        self.assertIn('收讫日期', marked[footer_date['bbox']])
        with self.subTest('A general remark around the author list is not publication metadata'):
            remark = line(228, span('The manuscript describes test station datasets.', 228, 8))
            self.assertNotIn(remark['bbox'], recognized([title, *authors, *offices, remark, abstract]))
        with self.subTest('A missing native author marker cannot prove a third affiliation'):
            first_author = line(147, span('ELI BECK', 147, 10), span('a,b', 143, 7))
            self.assertEqual(recognized([title, first_author, *authors[1:], *offices, abstract]), {})
        with self.subTest('Ordinary same-baseline letters are not author superscripts'):
            first_author = line(147, span('ELI BECK', 147, 10), span('a,b,c', 147, 7))
            self.assertEqual(recognized([title, first_author, *authors[1:], *offices, abstract]), {})
        with self.subTest('An affiliation sequence broken by a different index is not accepted'):
            another_office = line(181, span('d', 181, 5.6), span(' North Station, Oak Town', 181, 8, 'Times-I'))
            self.assertEqual(recognized([title, *authors, offices[0], another_office, offices[2], abstract]), {})
        with self.subTest('The native abstract boundary is required'):
            self.assertEqual(recognized([title, *authors, *offices, footer_date]), {})

    def test_jcli_print_frontmatter_uses_distinct_indexed_and_unindexed_author_units(self):
        from paperlocale.journals import jcli_author_frontmatter

        def span(text, baseline, size, italic=False):
            return dict(chars=[dict(c=ch) for ch in text], origin=(0, baseline), size=size,
                        font='Times-I' if italic else 'Times-R', flags=4)

        def line(y, *spans, width=260):
            return dict(bbox=(300 - width / 2, y - 8, 300 + width / 2, y + 2), dir=(1, 0), spans=spans)

        title = line(120, span('An example scientific title', 120, 15))
        date = line(232, span('(Manuscript received 30 May 2017, in ﬁnal form 8 June 2017)', 232, 8))
        abstract = line(254, span('ABSTRACT', 254, 8))
        after = line(275, span('Center for Research, University of Bay City', 275, 8, italic=True))
        doi = line(750, span('DOI: 10.1175/JCLI-D-17-1234.1', 750, 8), width=120)

        def footnote(label):
            return line(695, span(label, 695, 5.6), span(' Current afﬁliation: Test Office, Bay City', 695, 8))

        def recognized(lines, footer, publication=doi):
            all_lines = [title, *lines, date, abstract, after, footer]
            if publication is not None:
                all_lines.append(publication)
            return jcli_author_frontmatter([{'lines': all_lines}], fitz.Rect(0, 0, 600, 800))

        indexed = [
            line(149, span('ELI BECK,', 149, 10), span('a,b', 145, 7), span(' ANN SOW', 149, 10), span('c,d', 145, 7)),
            line(165, span('a', 165, 5.6), span(' Field Station, Gotham', 165, 8, italic=True)),
            line(175, span('b', 175, 5.6), span(' Faculty of Arts,', 175, 8, italic=True)),
            line(185, span('Bay City', 185, 8, italic=True), width=70),
            line(195, span('c', 195, 5.6), span(' West Observatory, Coast Town', 195, 8, italic=True)),
        ]
        unindexed = [
            line(149, span('ELI BECK', 149, 10), span('a', 145, 7)),
            line(169, span('Test Bureau, South County', 169, 8, italic=True)),
            line(179, span('Regional Office, Bay City', 179, 8, italic=True)),
            line(201, span('ANNE SOW AND JAMES LEE', 201, 10)),
            line(221, span('Research Station, Coast Town', 221, 8, italic=True)),
        ]
        for layout, label in ((indexed, 'd'), (unindexed, 'a')):
            with self.subTest('Preserve only the verified frontmatter', label=label):
                marked = recognized(layout, footnote(label))
                self.assertEqual(set(marked), {item['bbox'] for item in [*layout, date]})
                self.assertIn('收讫日期', marked[date['bbox']])
            with self.subTest('The source DOI and real footer marker are mandatory', label=label):
                self.assertEqual(recognized(layout, footnote(label), publication=None), {})
                inline_doi = line(338, span('DOI: 10.1175/JCLI-D-17-1234.1', 338, 8))
                self.assertEqual(recognized(layout, footnote(label), publication=inline_doi), {})
                self.assertEqual(recognized(layout, footnote('z')), {})
        with self.subTest('An ordinary prose line may not be mistaken for an address wrap'):
            prose = line(185, span('We used observations from the Bay City site.', 185, 8), width=140)
            self.assertEqual(recognized([*indexed[:3], prose, indexed[4]], footnote('d')), {})
        with self.subTest('A nearby prose line may not stand in for a second author'):
            paragraph = line(201, span('The experiments start in spring.', 201, 10))
            self.assertEqual(recognized([*unindexed[:3], paragraph, unindexed[4]], footnote('a')), {})

    def test_jcli_native_metadata_respects_original_paragraph_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = self.make_source(Path(tmp), journal=False)
            with patch('paperlocale.journals.jcli_author_frontmatter', return_value={}) as classify:
                general = extract_layout(source)
                self.assertEqual(general['schema'], 1)
                classify.assert_not_called()

                compatible = extract_layout(source, paragraph=True, jcli_author_metadata=False)
                self.assertEqual(compatible['schema'], 2)
                self.assertNotIn('jcli_author_metadata_revision', compatible)
                classify.assert_not_called()

                extract_layout(source, paragraph=True)
                classify.assert_called_once()

    def test_asce_explicit_font_style_ends_heading_group(self):
        from paperlocale.journals import publisher_style_flags
        from paperlocale.paragraph_layout import paragraph_groups
        self.assertEqual(publisher_style_flags('asce', 'AdvOT555e2c97.BI', 4), 22)
        self.assertEqual(publisher_style_flags('generic', 'AdvOT555e2c97.BI', 4), 4)
        self.assertEqual(publisher_style_flags('asce', 'Unknown.BI', 4), 4)
        # 错误 flag 使极窄标题与长正文连成一段；恢复字重后两块分别排版。
        blocks=[]
        for ident, text, rect, font in [('heading','RF',[40,100,53,110],'AdvOT555e2c97.BI'),
                                      ('body','To enhance the regression accuracy.',[40,116,290,220],'AdvOT483a8203')]:
            flags=publisher_style_flags('asce',font,4)
            blocks.append(dict(id=ident,text=text,rect=rect,page=5,kind='body',
                               parts=[dict(text=text,fixed=False,size=9.5,bold=bool(flags & 16),rect=rect)]))
        self.assertEqual(paragraph_groups(blocks), [['heading'], ['body']])

    def make_source(self, root, journal=True):
        source = root/'source.pdf'
        with fitz.open() as doc:
            page = doc.new_page(width=600, height=800)
            if journal:
                page.insert_text((40,30), 'J. Hydrol. Eng., 2021, 26(7): 04021022', fontsize=8)
            page.insert_text((6.4 if journal else 15,700), 'Downloaded from ascelibrary.org. For personal use only.', fontsize=7, rotate=90)
            page.insert_text((40,100), 'The experiment describes the water response.', fontsize=10)
            page.insert_text((40,200), 'Independent observations confirm this result.', fontsize=11)
            doc.save(source)
        return source

    def test_asce_margin_protected_and_rotated_body_still_requires_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source = self.make_source(root)
            self.assertEqual(identify_journal(source)['family'], 'asce')
            plan = extract_layout(source, paragraph=True)
            margin = next(b for b in plan['blocks'] if 'Downloaded' in b['text'])
            self.assertEqual(margin['kind'], 'preserve')
            self.assertIn('asce', margin['preserve_reason'])
            self.assertEqual(margin['rect'][0], 0)
            save_json(root/'plan.json', plan)
            load_plan(source, root/'plan.json', paragraph=True)
            self.assertTrue(any(b['kind']=='body' and 'experiment' in b['text'] for b in plan['blocks']))
            with fitz.open(source) as doc:
                doc[0].insert_text((290,700), 'A rotated scientific paragraph must not be skipped.', fontsize=8, rotate=90)
                doc.save(root/'rotated.pdf')
            plan = extract_layout(root/'rotated.pdf', paragraph=True)
            self.assertTrue(any(b['kind']=='review' and 'rotated' in b['text'] for b in plan['blocks']))

    def test_unknown_does_not_guess_and_old_plan_remains_loadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=self.make_source(root, journal=False)
            self.assertEqual(identify_journal(source)['name'], 'unknown')
            plan=extract_layout(source, paragraph=True)
            self.assertTrue(any(b['kind']=='review' for b in plan['blocks']))
            # 无旋转辅助文字的旧计划仍按旧版规则复核，不自动套用新期刊策略。
            with fitz.open() as doc:
                p=doc.new_page();p.insert_text((40,100),'Independent observations confirm this result.')
                doc.save(root/'old.pdf')
            plan=extract_layout(root/'old.pdf',paragraph=True,journal_adapt=False)
            save_json(root/'plan.json', plan)
            self.assertNotIn('journal', load_plan(root/'old.pdf',root/'plan.json',paragraph=True)[0])

    def test_failed_attempt_can_restore_exact_checkpoint_and_stale_menu_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=self.make_source(root); run=root/'run'
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            manifest_before=(run/'run_manifest.json').read_bytes()
            error=LocatedError('溢出',[
                {'id':'a','source':'Actual source sentence.', 'pages':[2], 'font_size':8},
                {'id':'a','source':'Actual source sentence.', 'pages':[3], 'font_size':8}], 'layout')
            report=record_error(error,run)
            with self.assertRaises(ValueError):apply_choice(run,'s','old-error')
            apply_choice(run,'f',report['error_id'])
            self.assertEqual(json.loads((run/'repair_choices.json').read_text())['font_sizes']['a'],7.2)
            (run/'failed-attempt.txt').write_text('new')
            again=record_error(error,run)
            apply_choice(run,'b',again['error_id'])
            self.assertFalse((run/'failed-attempt.txt').exists())
            self.assertFalse((run/'repair_choices.json').exists())
            self.assertEqual((run/'run_manifest.json').read_bytes(),manifest_before)
            self.assertEqual(digest(source),load_manifest(run)['source_sha256'])

    def test_skip_keeps_original_pdf_text_and_records_partial_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=self.make_source(root);run=root/'run'
            # 加入原生图形，使测试页具有论文页面的可见墨迹；QA 空白页门禁照常运行。
            with fitz.open(source) as doc:
                doc[0].draw_rect(fitz.Rect(40,350,280,500),color=(.4,.4,.4),fill=(.8,.8,.8))
                doc.save(root/'graphic.pdf')
            (root/'graphic.pdf').replace(source)
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            plan=extract_layout(source,paragraph=True);save_json(run/'layout_plan.json',plan)
            _, units=load_plan(source,run/'layout_plan.json',paragraph=True)
            unit=next(u for u in units if 'experiment' in u['source'])
            report=record_error(LocatedError('内容校验失败',[unit_location(unit)],'translation'),run)
            apply_choice(run,'s',report['error_id'])
            font=root/'cjk.ttf';font.write_bytes(fitz.Font('china-s').buffer)
            class Provider(TranslationProvider):
                sources=[]
                def translate(self, segments, context):
                    self.sources.extend(s.source for s in segments)
                    return [Translation(s.id,'独立观测证实了此结果。') for s in segments]
            provider=Provider()
            with patch('paperlocale.layout_detection.detect_regions',return_value=[]):
                result=run_preserved(run,provider=provider,domain=load_domain_pack('ecology'),
                                     plan_path=None,font_file=font,paragraph=True,generate_qa=True)
            self.assertEqual(result['status'],'qa_generated')
            self.assertFalse(any('experiment' in s for s in provider.sources))
            with fitz.open(result['rendered_pdf']) as doc,fitz.open(source) as original:
                text=doc[0].get_text()
                self.assertIn('The experiment describes the water response.',text)
                self.assertIn('独立观测',text)
                self.assertEqual(doc[0].search_for('The experiment'),original[0].search_for('The experiment'))
            coverage=json.loads((run/'translation_coverage.json').read_text())
            self.assertFalse(coverage['translation_complete'])
            self.assertEqual(coverage['user_skipped_segments'][0]['id'],unit['id'])

    def test_cli_letter_menu_retry_once_and_quit_has_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=self.make_source(root);run=root/'run'
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            calls=[]
            def operation():
                calls.append(1)
                if len(calls)==1: raise ValueError('test failure')
                return 0
            with patch('builtins.input',return_value='r'):
                self.assertEqual(interactive_run(operation,run),0)
            self.assertEqual(len(calls),2)
            with patch('builtins.input',return_value='q'):
                self.assertEqual(interactive_run(lambda: (_ for _ in ()).throw(ValueError('stop')),run),1)

    def test_extraction_skip_preserves_review_block_without_editing_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=self.make_source(root,journal=False);run=root/'run'
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            plan=extract_layout(source,paragraph=True);save_json(run/'layout_plan.json',plan)
            before=(run/'layout_plan.json').read_bytes()
            with self.assertRaises(LocatedError) as caught:
                load_plan(source,run/'layout_plan.json',paragraph=True)
            report=record_error(caught.exception,run)
            self.assertEqual(report['items'][0]['pages'],[1])
            apply_choice(run,'s',report['error_id'])
            choices=json.loads((run/'repair_choices.json').read_text())
            # 未识别刊物仍先询问用户；明确选择后只改变运行时分类，不伪造自动计划。
            updated,units=load_plan(source,run/'layout_plan.json',paragraph=True,
                                   skip_block_ids=set(choices['skip_blocks']))
            self.assertTrue(units)
            self.assertTrue(any(b['preserve_reason']=='用户选择跳过，保留原文' for b in updated['blocks']))
            self.assertEqual(before,(run/'layout_plan.json').read_bytes())

    def test_old_preservation_report_keeps_only_the_bound_source_block(self):
        """旧断点只有重试。通过唯一字形证据恢复跳过，保留真实源字形且明确部分翻译。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self.make_source(root)
            with fitz.open(source) as doc:
                doc[0].draw_rect(fitz.Rect(40,350,280,500), color=(.4,.4,.4), fill=(.8,.8,.8))
                doc.save(root/'graphic.pdf')
            (root/'graphic.pdf').replace(source)
            run = root/'run'
            manifest = initialize_run(source_pdf=source, run_dir=run, source_language='en', target_language='zh-CN')
            manifest['layout_mode'] = 'paragraph'
            save_manifest(run, manifest)
            plan = extract_layout(source, paragraph=True)
            save_json(run/'layout_plan.json', plan)
            original_plan = (run/'layout_plan.json').read_bytes()
            source_hash = digest(source)
            block = next(b for b in plan['blocks'] if 'experiment' in b['text'])
            part = block['parts'][0]
            char = part['chars'][0]
            # 0.8.5 几何报错没有区块 ID；坐标比文本搜索更能区分重复字符。
            region = {'page': block['page'], 'rect': char['rect']}
            old_item = {'source': part['text'], 'pages': [block['page']], 'character': char['text'],
                        'origin': char['origin'], 'regions': [region]}
            report = record_error(LocatedError('第1页正文字符没有安全删除范围', [old_item], 'preservation'), run)
            report['actions'] = [action for action in report['actions'] if action['key'] in {'r','q'}]
            save_json(run/'error_report.json', report)
            self.assertEqual(preservation_skip_blocks(run, manifest, [old_item]), {block['id']})
            wrong = {**old_item, 'origin': [char['origin'][0]+.1, char['origin'][1]]}
            self.assertEqual(preservation_skip_blocks(run, manifest, [wrong]), set())
            self.assertEqual(preservation_skip_blocks(run, manifest, [{**old_item, 'id': None}]), set())
            self.assertEqual(preservation_skip_blocks(run, {**manifest, 'status': 'collected'}, [old_item]), set())
            apply_choice(run, 's', report['error_id'])

            class LocalProvider(TranslationProvider):
                def translate(self, segments, context):
                    self.sources = [s.source for s in segments]
                    return [Translation(s.id, '独立观测证实了此结果。') for s in segments]

            font = root/'cjk.ttf'
            font.write_bytes(fitz.Font('china-s').buffer)
            provider = LocalProvider()
            with patch('paperlocale.layout_detection.detect_regions', return_value=[]):
                result = run_preserved(run, provider=provider, domain=load_domain_pack('ecology'),
                                       plan_path=None, font_file=font, paragraph=True)
            self.assertEqual(result['status'], 'qa_generated')
            self.assertEqual(provider.sources, ['Independent observations confirm this result.'])
            coverage = json.loads((run/'translation_coverage.json').read_text())
            self.assertFalse(coverage['translation_complete'])
            self.assertEqual(coverage['user_skipped_blocks'], [block['id']])
            preserved = next(item for item in coverage['preserved_blocks'] if item['id'] == block['id'])
            self.assertEqual(preserved['regions'], [{'page': block['page'], 'rect': block['rect']}])
            self.assertEqual((run/'layout_plan.json').read_bytes(), original_plan)
            self.assertEqual(digest(source), source_hash)
            with fitz.open(source) as original, fitz.open(result['rendered_pdf']) as candidate:
                self.assertEqual(candidate[0].search_for(block['text']), original[0].search_for(block['text']))
                self.assertIn('独立观测', candidate[0].get_text())

    def test_corrupt_backup_refuses_rollback_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=self.make_source(root);run=root/'run'
            initialize_run(source_pdf=source,run_dir=run,source_language='en',target_language='zh-CN')
            report=record_error(ValueError('failed'),run);apply_choice(run,'r',report['error_id'])
            undo=json.loads((run/'recovery_undo.json').read_text())
            (run/'recovery_backups'/undo['backup']/'run_manifest.json').write_text('{}')
            current=(run/'run_manifest.json').read_bytes()
            report=record_error(ValueError('failed again'),run)
            with self.assertRaisesRegex(ValueError,'备份内容已变化'):
                apply_choice(run,'b',report['error_id'])
            self.assertEqual(current,(run/'run_manifest.json').read_bytes())

    def test_repeated_original_figure_marks_are_not_missing_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'figure.pdf'
            with fitz.open() as doc:
                page=doc.new_page()
                page.insert_text((40,100),'Independent observations confirm this result.')
                # 中间插入另一绘制位置，复现散点图的不同原生块回到同一坐标。
                page.insert_text((100,300),'G',fontsize=10)
                page.insert_text((160,330),'K',fontsize=10)
                page.insert_text((100,300),'G',fontsize=10)
                doc.save(source)
            detections=[{'page':1,'rect':[80,275,140,315],'kind':'figure'}]
            plan=extract_layout(source,detections,paragraph=True)
            marks=[b for b in plan['blocks'] if b['text']=='G']
            self.assertEqual(len(marks),2)
            self.assertEqual(marks[0]['id'],marks[1]['id'])
            self.assertTrue(all(b['kind']=='figure' for b in marks))
            save_json(root/'plan.json',plan)
            _,units=load_plan(source,root/'plan.json',detections,paragraph=True)
            self.assertTrue(units)
