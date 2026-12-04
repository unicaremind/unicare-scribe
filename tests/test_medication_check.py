"""用药安全核对 via unicare-studio: minimal input, findings mapped back to facts, failures explicit."""
from unittest import TestCase
import _bootstrap
from fastapi.testclient import TestClient
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.adapters.safety.medication import MedicationCheck, request_from
from unicare_scribe.application.errors import ApplicationError
import test_connotation_qc as _qc_tests

KEY = 'k' * 32


def fact(fid, key, text, polarity='affirmed', item=None):
    return {'fact_id': fid, 'field_key': key, 'item_id': item, 'value': {'kind': 'text', 'text': text}, 'polarity': polarity}


SNAP = {'revision': 4, 'facts': [
    fact('f1', 'chief_complaint', '咳嗽三天，张三'),  # narrative never leaves
    fact('a1', 'allergy', '青霉素过敏'),
    fact('a2', 'allergy', '无磺胺过敏', 'denied'),
    fact('m1', 'plan.medications.name', '阿莫西林胶囊', item='i1'),
    fact('m2', 'plan.medications.dose', '0.5g', item='i1'),
]}


class TestAdapter(TestCase):
    def test_sends_only_allergies_and_drug_names(self):
        payload, by_drug, by_allergy = request_from(SNAP)
        self.assertEqual(payload, {'allergies': [{'text': '青霉素过敏', 'polarity': 'affirmed'}, {'text': '无磺胺过敏', 'polarity': 'denied'}],
                                   'medications': [{'name': '阿莫西林胶囊'}]})
        self.assertNotIn('张三', str(payload))
        self.assertEqual(by_drug['阿莫西林胶囊'], ('m1', 'i1'))

    def test_maps_findings_back_to_facts_blocks_first(self):
        sent = []
        def transport(p):
            sent.append(p)
            return 200, {'rulesetVersion': 'seed-1', 'reviewed': False, 'findings': [
                {'code': 'duplicate_drug', 'severity': 'warn', 'drug': '阿莫西林胶囊', 'message': 'dup'},
                {'code': 'allergy_conflict', 'severity': 'block', 'drug': '阿莫西林胶囊', 'related': '青霉素过敏', 'classLabel': '青霉素类', 'message': '冲突'},
                {'code': 'evil', 'severity': 'block', 'drug': 'x'}]}
        r = MedicationCheck('http://medical-agent:8000', KEY, transport=transport).check(SNAP)
        self.assertEqual([f['code'] for f in r['findings']], ['allergy_conflict', 'duplicate_drug'])
        top = r['findings'][0]
        self.assertEqual((top['fact_id'], top['item_id'], top['allergy_fact_id'], top['class_label']), ('m1', 'i1', 'a1', '青霉素类'))
        self.assertEqual((r['reviewed'], r['ruleset_version'], r['revision']), (False, 'seed-1', 4))

    def test_no_medications_no_call_and_failures_are_explicit(self):
        calls = []
        r = MedicationCheck('http://x', KEY, transport=lambda p: calls.append(p)).check({'revision': 2, 'facts': [fact('a1', 'allergy', '青霉素过敏')]})
        self.assertEqual((r['checked'], r['findings'], calls), (False, [], []))
        for transport in (lambda p: (500, None), lambda p: (200, {'x': 1}), lambda p: 1 / 0):
            with self.assertRaises(ApplicationError) as e:
                MedicationCheck('http://x', KEY, transport=transport).check(SNAP)
            self.assertEqual(e.exception.code, 'medcheck_unavailable')
        with self.assertRaises(ValueError):
            MedicationCheck('http://x', 'short')

    def test_streams_bounded_response_and_logs_safe_failure(self):
        import httpx
        from unittest.mock import patch
        original = httpx.Client
        class HugeBody(httpx.SyncByteStream):
            def __iter__(self): yield b'x' * 500_001
        def client(**kwargs):
            return original(transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=HugeBody())), **kwargs)
        mc = MedicationCheck('http://x', KEY)
        with patch('httpx.Client', side_effect=client):
            self.assertEqual(mc._post({}), (502, None))
        broken = MedicationCheck('http://x', KEY, transport=lambda p: (_ for _ in ()).throw(OSError('conn refused')))
        with self.assertLogs('unicare_scribe.adapters.safety.medication', level='WARNING') as cm:
            with self.assertRaises(ApplicationError) as caught:
                broken.check(SNAP)
        self.assertEqual(caught.exception.code, 'medcheck_unavailable')
        joined = '\n'.join(cm.output)
        self.assertIn('medcheck_request_failed', joined)
        self.assertNotIn(KEY, joined)


class TestRoute(TestCase):
    setUp = _qc_tests.TestHTTP.setUp

    def test_route(self):
        class Fake:
            def check(self, snapshot): return {'revision': snapshot['revision'], 'findings': [], 'checked': True, 'reviewed': False, 'ruleset_version': 's'}
        c = TestClient(create_app(self.repo, self.auth, templates=self.templates, allowed_origin='http://testserver', medication_check=Fake()))
        self.assertTrue(c.get('/api/bootstrap', headers=self.h).json()['medication_check'])
        rev = self.repo.snap['revision']
        self.assertEqual(c.post(f'/api/drafts/{_qc_tests.DRAFT}/medication-check', headers=self.h, json={'base_revision': rev}).json()['revision'], rev)
        self.assertEqual(c.post(f'/api/drafts/{_qc_tests.DRAFT}/medication-check', headers=self.h, json={'base_revision': rev + 1}).json()['error']['code'], 'stale_revision')
        self.assertEqual(c.post(f'/api/drafts/{_qc_tests.DRAFT}/medication-check', json={'base_revision': rev}).status_code, 401)
        off = TestClient(create_app(self.repo, self.auth, templates=self.templates, allowed_origin='http://testserver'))
        self.assertFalse(off.get('/api/bootstrap', headers=self.h).json()['medication_check'])
        self.assertEqual(off.post(f'/api/drafts/{_qc_tests.DRAFT}/medication-check', headers=self.h, json={'base_revision': rev}).status_code, 404)
