"""Exercise the real subprocess timeout and the existing bounded recovery loop."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

from paperlocale.contracts import read_jsonl, segment_id, write_jsonl_atomic
from paperlocale.diagnostics import LocatedError, SplitCodexBatchTimeout, print_context, record_error
from paperlocale.domains import load_domain_pack
from paperlocale.error_categories import classify
from paperlocale.pipeline import translate_segment_file
from paperlocale.providers import CodexLocalProvider, Segment, Translation, TranslationContext, TranslationProvider
from paperlocale.recovery import _transient, print_error, run_waiting


class CodexTimeoutTests(unittest.TestCase):
    def check_timeout(self, persistent):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / 'codex-fixture'
            count = root / 'calls'
            executable.write_text(
                f'#!{sys.executable}\n'
                'import json, sys, time\n'
                'from pathlib import Path\n'
                f'count = Path({str(count)!r})\n'
                'n = int(count.read_text()) + 1 if count.exists() else 1\n'
                'count.write_text(str(n))\n'
                f'if n == 1 or {persistent!r}: time.sleep(10)\n'
                'output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])\n'
                'output.write_text(json.dumps({"translations": {"s1": "土壤湿度。"}}))\n'
            )
            executable.chmod(0o700)
            provider = CodexLocalProvider(codex_bin=executable, timeout_seconds=2)
            context = TranslationContext('en', 'zh-CN', load_domain_pack('atmospheric-science'))
            waits = []

            def operation():
                try:
                    return provider.translate([Segment('probe', 'Soil moisture.')], context)
                except Exception as error:
                    # The pipeline wraps service failures before recovery sees them.
                    raise LocatedError(str(error), [], 'provider') from error

            def wait(delay):
                waits.append(delay)
                record = json.loads((root / 'waiting.json').read_text())
                if len(waits) == 1:
                    self.assertEqual(record['state'], 'retrying')
                    self.assertEqual(count.read_text(), '1')
                else:
                    self.assertEqual(record['state'], 'waiting')
                    self.assertEqual(count.read_text(), '2')
                    raise KeyboardInterrupt()

            if persistent:
                with self.assertRaises(KeyboardInterrupt):
                    run_waiting(operation, root, sleep=wait)
                self.assertEqual(len(waits), 2)
            else:
                result = run_waiting(operation, root, sleep=wait)
                self.assertEqual(result[0].target, '土壤湿度。')
                self.assertEqual(waits, [30])
            self.assertEqual(count.read_text(), '2')

    def test_timed_out_process_retries_once_and_returns_complete_response(self):
        self.check_timeout(False)

    def test_repeated_process_timeout_waits_after_one_retry(self):
        self.check_timeout(True)


class PipelineBatchTimeoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'segments.jsonl'
        self.target = self.root / 'translations.jsonl'
        self.audit = self.root / 'codex_batch_splits.jsonl'
        # 第一段占原文的一半；按字符量分出的两个子批应为一段和三段。
        self.rows = [{'source': s, 'id': segment_id(s)}
                     for s in ('a' * 30, 'b' * 10, 'c' * 10, 'd' * 10)]
        write_jsonl_atomic(self.source, self.rows)
        self.provider = CodexLocalProvider(model='gpt-6.2-sol', reasoning_effort='medium', codex_bin=sys.executable)
        self.identity = {'provider': 'codex-local', 'model': 'gpt-6.2-sol', 'reasoning_effort': 'medium'}
        self.provider.provenance = Mock(return_value=self.identity)
        self.domain = load_domain_pack('atmospheric-science')

    def translate(self, provider=None, **options):
        return translate_segment_file(segments_path=self.source, translations_path=self.target,
                                      provider=provider or self.provider, domain=self.domain, **options)

    @staticmethod
    def timeout():
        return TimeoutExpired(['codex', '--output-schema', 'private-tmp-path.json'], 1800)

    @staticmethod
    def accepted(batch, context):
        return [Translation(segment.id, '译文。') for segment in batch]

    def test_first_child_saved_second_timeout_waits_then_resume_requests_only_missing(self):
        def respond(batch, context):
            if len(batch) != 1:
                raise self.timeout()
            return self.accepted(batch, context)

        def stop_waiting(delay):
            self.assertEqual(json.loads((self.root / 'waiting.json').read_text())['state'], 'waiting')
            raise KeyboardInterrupt

        with patch.object(self.provider, 'translate', side_effect=respond) as calls:
            with self.assertRaises(KeyboardInterrupt):
                run_waiting(self.translate, self.root, sleep=stop_waiting)
            self.assertEqual([len(call.args[0]) for call in calls.call_args_list], [4, 1, 3])
            contexts = [call.args[1] for call in calls.call_args_list]
            self.assertTrue(all(context is contexts[0] for context in contexts))
        ids = [row['id'] for row in self.rows]
        self.assertEqual(read_jsonl(self.audit), [{
            'reason': 'codex_process_timeout', 'timeout_seconds': 1800,
            'parent_ids': ids, 'parent_characters': 60,
            'child_ids': [ids[:1], ids[1:]], 'child_characters': [30, 30],
        }])
        self.assertEqual([row['id'] for row in read_jsonl(self.target)], ids[:1])
        with patch.object(self.provider, 'translate', side_effect=self.accepted) as resume:
            self.assertEqual(self.translate(), (1, 3))
            self.assertEqual(self.translate(), (4, 0))
            self.assertEqual([s.id for s in resume.call_args.args[0]], ids[1:])
            self.assertEqual(resume.call_count, 1)
        self.assertEqual([row['provider'] for row in read_jsonl(self.target)], [self.identity] * 4)

    def test_only_original_timed_out_batch_is_split(self):
        data = self.rows + [{'source': 'e', 'id': segment_id('e')}]
        write_jsonl_atomic(self.source, data)

        def respond(batch, context):
            if len(batch) == 4:
                raise self.timeout()
            return self.accepted(batch, context)

        with patch.object(self.provider, 'translate', side_effect=respond) as calls:
            self.assertEqual(self.translate(max_segments=4), (0, 5))
            self.assertEqual([len(call.args[0]) for call in calls.call_args_list], [4, 1, 3, 1])
        self.assertEqual([item['id'] for item in read_jsonl(self.target)], [row['id'] for row in data])

    def test_first_child_timeout_stops_before_its_sibling_and_logs_no_command(self):
        with patch.object(self.provider, 'translate', side_effect=self.timeout()) as calls:
            with self.assertRaises(SplitCodexBatchTimeout) as caught:
                self.translate()
            self.assertEqual(calls.call_count, 2)
        failure = caught.exception
        self.assertEqual([i['id'] for i in failure.items], [self.rows[0]['id']])
        self.assertFalse(_transient(failure))
        self.assertEqual(classify(failure, 'provider')['code'], 'service.timeout')
        stream = io.StringIO()
        with redirect_stderr(stream):
            print_error(failure)
            print_context(record_error(failure, self.root))
        self.assertNotIn('private-tmp-path', stream.getvalue())
        self.assertNotIn('--output-schema', stream.getvalue())
        self.assertNotIn(self.rows[0]['source'], stream.getvalue())
        self.assertFalse(self.target.exists())

    def test_only_codex_initial_multisegment_process_timeout_splits(self):
        other = Mock(spec=TranslationProvider, max_batch_segments=None, max_batch_characters=None)
        for provider, options, error in (
            (self.provider, {'max_segments': 1}, self.timeout()),
            (self.provider, {'contract_repair': False}, self.timeout()),
            (other, {}, self.timeout()),
            (self.provider, {}, RuntimeError('HTTP 401 authentication')),
            (self.provider, {}, RuntimeError('HTTP 429 rate limit')),
            (self.provider, {}, ConnectionError('connection interrupted')),
            (self.provider, {}, ValueError('invalid JSON schema')),
        ):
            with self.subTest(provider=type(provider), options=options, error=type(error)):
                with patch.object(provider, 'translate', side_effect=error) as calls:
                    with self.assertRaises(LocatedError) as caught:
                        self.translate(provider, **options)
                    self.assertEqual(calls.call_count, 1)
                self.assertIs(caught.exception.__cause__, error)
                self.assertNotIsInstance(caught.exception, SplitCodexBatchTimeout)
                self.assertFalse(self.audit.exists())

    def test_no_timeout_keeps_original_plan(self):
        with patch.object(self.provider, 'translate', side_effect=self.accepted) as calls:
            self.assertEqual(self.translate(), (0, 4))
            self.assertEqual(calls.call_count, 1)
        self.assertFalse(self.audit.exists())

    def test_contract_repair_timeout_does_not_split(self):
        def respond(batch, context):
            if context.repair_feedback:
                raise self.timeout()
            return [Translation(segment.id, '') for segment in batch]

        with patch.object(self.provider, 'translate', side_effect=respond) as calls:
            with self.assertRaises(LocatedError) as caught:
                self.translate()
            self.assertEqual(calls.call_count, 2)
        self.assertNotIsInstance(caught.exception, SplitCodexBatchTimeout)
        self.assertFalse(self.audit.exists())

    def test_split_child_contract_repair_timeout_retains_exhausted_budget(self):
        def respond(batch, context):
            if len(batch) == 4 or context.repair_feedback:
                raise self.timeout()
            # 第二子批内两段通过；剩余一段的修订超时仍应保留已写入的三段。
            return [Translation(s.id, '' if s.id == self.rows[-1]['id'] else '译文。') for s in batch]

        with patch.object(self.provider, 'translate', side_effect=respond) as calls:
            with self.assertRaises(SplitCodexBatchTimeout) as caught:
                self.translate()
            self.assertEqual([len(call.args[0]) for call in calls.call_args_list], [4, 1, 3, 1])
        self.assertFalse(_transient(caught.exception))
        self.assertEqual([r['id'] for r in caught.exception.items], [self.rows[-1]['id']])
        self.assertEqual([r['id'] for r in read_jsonl(self.target)], [r['id'] for r in self.rows[:-1]])
        self.assertEqual(len(read_jsonl(self.audit)), 1)
