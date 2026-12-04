import copy
from concurrent.futures import Future
import json
import unittest
from unittest.mock import patch

from disciplinarios.redaction import (RedactionError, generate_synthesis, minimal_reports,
                                    private_json, render_synthesis, validate_synthesis)
from tools.private_redaction_gateway import Jobs


class PrivateRedactionTests(unittest.TestCase):
    def setUp(self):
        self.reports = [{'id': 'r1', 'date': '2026-12-03', 'incident': 'No hace caso en clase. Contesta mal.',
                         'student_name': 'Nombre privado', 'correction': 'Expulsión de tres días'},
                        {'id': 'r2', 'date': '2026-12-04', 'incident': 'Agrede a un compañero en el recreo.'}]
        self.value = {'sentences': [
            {'text': 'Desatiende las indicaciones y responde de forma inadecuada.',
             'evidence': [{'id': 'r1', 'quote': 'No hace caso en clase. Contesta mal.'}]},
            {'text': 'También se comunica una agresión a un compañero en el recreo.',
             'evidence': [{'id': 'r2', 'quote': 'Agrede a un compañero en el recreo.'}]}], 'review_ids': []}

    def test_only_incidents_ids_and_dates_are_sent(self):
        minimal = minimal_reports(self.reports)
        self.assertEqual(set(minimal[0]), {'id', 'date', 'incident'})
        self.assertNotIn('Nombre privado', json.dumps(minimal))
        self.assertNotIn('Expulsión', json.dumps(minimal))

    def test_unrelated_records_and_invented_quotes_are_rejected(self):
        for key, quote in [('unselected', 'No hace caso'), ('r1', 'Golpea al profesor')]:
            with self.subTest(key=key):
                value = copy.deepcopy(self.value)
                value['sentences'][0]['evidence'] = [{'id': key, 'quote': quote}]
                with self.assertRaises(RedactionError):
                    validate_synthesis(value, self.reports)

    def test_every_omitted_part_is_marked_for_review(self):
        value = copy.deepcopy(self.value)
        value['sentences'] = value['sentences'][:1]
        self.assertEqual(validate_synthesis(value, self.reports)['review_ids'], ['r2'])

    def test_count_and_period_are_added_from_source_not_model(self):
        text = render_synthesis(self.value, self.reports)
        self.assertIn('2 partes de disciplina', text)
        self.assertIn('entre el 03/12/2026 y el 04/12/2026', text)
        self.assertNotIn('Expulsión', text)
        self.assertNotIn('pendientes', text)
        self.assertNotIn('\n', text)

    def test_unverifiable_and_empty_model_output_rejected(self):
        for value in (None, {}, {'sentences': [], 'review_ids': []}):
            with self.assertRaises(RedactionError):
                validate_synthesis(value, self.reports)

    def test_network_never_uses_cloud_or_remote_host(self):
        for url in ('https://example.com', 'http://example.com', 'http://user:pass@127.0.0.1:80'):
            with self.assertRaises(RedactionError):
                private_json(url)

    def test_size_duplicate_and_selection_limits(self):
        for reports in ([], self.reports * 30, [self.reports[0], self.reports[0]],
                        [{**self.reports[0], 'incident': 'x' * 17000}]):
            with self.assertRaises(RedactionError):
                minimal_reports(reports)

    def extraction_response(self):
        return {'message': {'content': json.dumps({'items': [
            {'id': f'R{i + 1}', 'quotes': [r['incident']], 'review': False} for i, r in enumerate(self.reports)]})}}

    def test_sources_are_extracted_before_the_separate_writing_pass(self):
        written = {'draft': ' '.join(s['text'] for s in self.value['sentences']), 'used_ids': ['R1', 'R2'], 'review_ids': []}
        response = {'message': {'content': json.dumps(written)}}
        with patch('disciplinarios.redaction.private_json', side_effect=[self.extraction_response(), response]) as model:
            result = generate_synthesis(self.reports)
        self.assertEqual(result['sentences'][0]['text'], written['draft'])
        self.assertEqual([e['id'] for e in result['sentences'][0]['evidence']], ['r1', 'r2'])
        self.assertEqual(model.call_count, 2)
        inputs = json.loads(model.call_args_list[0].args[1]['messages'][-1]['content'])
        self.assertEqual([r['id'] for r in inputs['reports']], ['R1', 'R2'])
        payload = model.call_args.args[1]
        self.assertNotIn('Nombre privado', json.dumps(payload))
        self.assertIn('HECHOS', payload['messages'][0]['content'])

    def test_bad_writing_response_retries_once_but_does_not_offer_a_placeholder(self):
        written = {'draft': ' '.join(s['text'] for s in self.value['sentences']), 'used_ids': ['R1', 'R2'], 'review_ids': []}
        response = {'message': {'content': json.dumps(written)}}
        fail = {'message': {'content': '{}'}}
        with patch('disciplinarios.redaction.private_json', side_effect=[self.extraction_response(), fail, response]) as model:
            generate_synthesis(self.reports)
        self.assertEqual(model.call_count, 3)
        with patch('disciplinarios.redaction.private_json', side_effect=[self.extraction_response(), fail, fail]):
            with self.assertRaises(RedactionError):
                generate_synthesis(self.reports)

    def test_invented_extraction_quote_is_rejected_before_writing(self):
        bad = {'message': {'content': json.dumps({'items': [
            {'id': 'R1', 'quotes': ['Algo que no figura en el parte.'], 'review': False},
            {'id': 'R2', 'quotes': [self.reports[1]['incident']], 'review': False}]})}}
        with patch('disciplinarios.redaction.private_json', return_value=bad) as model:
            with self.assertRaises(RedactionError):
                generate_synthesis(self.reports)
        self.assertEqual(model.call_count, 1)

    def test_ambiguous_reports_are_not_sent_to_the_writing_pass(self):
        extracted = self.extraction_response()
        data = json.loads(extracted['message']['content'])
        data['items'][1]['review'] = True
        extracted['message']['content'] = json.dumps(data)
        written = {'draft': self.value['sentences'][0]['text'], 'used_ids': ['R1'], 'review_ids': []}
        with patch('disciplinarios.redaction.private_json', side_effect=[extracted, {'message': {'content': json.dumps(written)}}]) as model:
            value = generate_synthesis(self.reports)
        self.assertIn('r2', value['review_ids'])
        self.assertNotIn(self.reports[1]['incident'], model.call_args.args[1]['messages'][-1]['content'])

    def test_bad_json_or_truncated_response_is_not_a_draft(self):
        for response in ({'message': {'content': 'bad'}},
                         {'message': {'content': json.dumps(self.value)}, 'done_reason': 'length'}):
            with patch('disciplinarios.redaction.private_json', return_value=response):
                with self.assertRaises(RedactionError):
                    generate_synthesis(self.reports)


class RedactionJobsTests(unittest.TestCase):
    def test_only_one_active_job_and_completed_job_is_pollable(self):
        future = Future()
        with patch('tools.private_redaction_gateway.ThreadPoolExecutor') as executor:
            executor.return_value.submit.return_value = future
            jobs = Jobs()
            key = jobs.start([])
            self.assertIsNotNone(key)
            self.assertIsNone(jobs.start([]))
            self.assertEqual(jobs.get(key)['state'], 'pending')
            future.set_result({'sentences': [], 'review_ids': []})
            self.assertEqual(jobs.get(key)['state'], 'ready')

    def test_jobs_expire_without_persisting_content(self):
        with patch('tools.private_redaction_gateway.ThreadPoolExecutor'), \
             patch('tools.private_redaction_gateway.time.monotonic', return_value=100) as clock:
            jobs = Jobs()
            key = jobs.start([])
            clock.return_value = 1001
            self.assertEqual(jobs.get(key)['state'], 'error')
            self.assertEqual(jobs.items, {})


if __name__ == '__main__':
    unittest.main()
