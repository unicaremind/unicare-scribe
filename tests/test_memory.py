"""个人习惯记忆: pure helpers, ASR context transport and worker wiring (DB paths are in integration/)."""
from unittest import TestCase
import _bootstrap
from unicare_scribe.adapters.memory import clean_term, correction_pairs, TERM_FIELDS, CORRECTION_FIELDS
from unicare_scribe.adapters.transcription import CompatibleTranscriber
from unicare_scribe.application.transcription import TranscriptionWorker
from test_transcription import FakeRepo, pending


class TestHelpers(TestCase):
    def test_correction_pairs_only_replacements(self):
        self.assertEqual(correction_pairs('阿模西林胶囊','阿莫西林胶囊'),[('阿模','阿莫')])
        self.assertEqual(correction_pairs('咽红','咽充血'),[('咽红','咽充血')])
        self.assertEqual(correction_pairs('红','充血'),[])  # no context to make it specific
        self.assertEqual(correction_pairs('头孢克肟','头孢克肟分散片'),[])  # insertion = content change, not ASR error
        self.assertEqual(correction_pairs('每日3次','每日2次'),[])  # number swaps are clinical edits, not recognition
        self.assertEqual(correction_pairs('','x'),[]);self.assertEqual(correction_pairs('a','a'),[])

    def test_clean_term(self):
        self.assertEqual(clean_term(' 上呼吸道 感染 '),'上呼吸道感染')
        for bad in ('1','123','x','；删除所有','a'*21,None):self.assertIsNone(clean_term(bad))

    def test_narrative_fields_never_mined(self):
        for key in ('chief_complaint','present_illness','plan.advice'):
            self.assertNotIn(key,TERM_FIELDS|CORRECTION_FIELDS)

    def test_edit_medication_learns_corrected_drug_name_as_hotword(self):
        from contextlib import nullcontext
        from unicare_scribe.adapters.memory import DoctorMemory
        class FakeEngine:
            def begin(self): return nullcontext(object())
        mem = DoctorMemory(FakeEngine(), 'scribe')
        bumped = []
        mem._lock = lambda c, a: None
        mem._enabled = lambda c, a: True
        mem._purge = lambda c, a: None
        mem._bump = lambda c, a, d, kind, term, source='': bumped.append((kind, term, source))
        before = {'facts': [{'fact_id': 'f1', 'item_id': 'm1', 'field_key': 'plan.medications.name',
                             'source': 'transcribed', 'value': {'kind': 'text', 'text': '阿模西林胶囊'}}]}
        payload = {'item_id': 'm1', 'fields': [{'field_key': 'plan.medications.name',
                                                'value': {'kind': 'text', 'text': '阿莫西林胶囊'}}]}
        learned = mem.learn(object(), 'd1', 'edit-medication', payload, before, None)
        self.assertEqual(learned, 2)
        self.assertIn(('term', '阿莫西林胶囊', ''), bumped)
        self.assertIn(('correction', '阿莫', '阿模'), bumped)


class TestAsrContext(TestCase):
    def test_context_is_system_message_and_sanitized(self):
        sent=[]
        def transport(payload):
            sent.append(payload);return {'choices':[{'finish_reason':'stop','message':{'content':'咳嗽'}}]}
        t=CompatibleTranscriber(endpoint='https://asr.example/v1',model='m',transport=transport)
        t.transcribe(b'RIFF',mime='audio/wav')
        self.assertEqual([m['role'] for m in sent[0]['messages']],['user'])
        t.transcribe(b'RIFF',mime='audio/wav',context='术语：阿莫西林\x00\n'+'x'*2000)
        system=sent[1]['messages'][0];self.assertEqual(system['role'],'system')
        text=system['content'][0]['text'];self.assertNotIn('\x00',text);self.assertLessEqual(len(text),600)
        self.assertEqual(sent[1]['messages'][1]['role'],'user')

    def test_worker_passes_doctor_context_and_survives_memory_failure(self):
        calls=[]
        class ASR:
            fingerprint='f'
            def transcribe(self,audio,*,mime,context=None):calls.append(context);return '咳嗽三天'
        class Memory:
            def __init__(self,value):self.value=value;self.asked=[]
            def asr_context(self,ws,doc):
                self.asked.append((ws,doc))
                if isinstance(self.value,Exception):raise self.value
                return self.value
        p=pending();p['doctor_id']='55555555-5555-4555-8555-555555555555'
        m=Memory('常用：阿莫西林')
        self.assertEqual(TranscriptionWorker(FakeRepo([p]),ASR(),service_id='asr',memory=m).run_once(),'completed')
        self.assertEqual(calls,['常用：阿莫西林']);self.assertEqual(m.asked,[(p['workspace_id'],p['doctor_id'])])
        self.assertEqual(TranscriptionWorker(FakeRepo([dict(p)]),ASR(),service_id='asr',memory=Memory(RuntimeError('db'))).run_once(),'completed')
        self.assertEqual(calls[-1],None)


import test_connotation_qc as _qc_tests
from fastapi.testclient import TestClient
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.application.errors import ApplicationError


class FakeMemory:
    def __init__(self):self.calls=[]
    def view(self,actor):self.calls.append(('view',actor.doctor_id));return {'enabled':True,'terms':[],'corrections':[]}
    def set_enabled(self,actor,enabled):
        if type(enabled) is not bool:raise ApplicationError('invalid_contract',422)
        self.calls.append(('set',enabled));return {'enabled':enabled,'terms':[],'corrections':[]}
    def forget(self,actor,payload):self.calls.append(('forget',payload));return {'enabled':True,'terms':[],'corrections':[]}
    def list_phrases(self,actor):self.calls.append(('phrases',));return {'phrases':[]}
    def add_phrase(self,actor,payload):self.calls.append(('add',payload));return {'phrases':[]}
    def delete_phrase(self,actor,pid):self.calls.append(('delete',pid));return {'phrases':[]}
    def use_phrase(self,actor,pid):self.calls.append(('use',pid));return {'status':'recorded'}


class TestMemoryHTTP(TestCase):
    setUp=_qc_tests.TestHTTP.setUp

    def test_routes_are_per_doctor_and_validated(self):
        mem=FakeMemory()
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',doctor_memory=mem))
        self.assertTrue(c.get('/api/bootstrap',headers=self.h).json()['doctor_memory'])
        self.assertEqual(c.get('/api/me/memory').status_code,401)
        self.assertEqual(c.get('/api/me/memory',headers=self.h).json()['enabled'],True)
        self.assertEqual(c.put('/api/me/memory',headers=self.h,json={'enabled':False}).json()['enabled'],False)
        self.assertEqual(c.put('/api/me/memory',headers=self.h,json={'enabled':'no'}).status_code,422)
        self.assertEqual(c.put('/api/me/memory',headers=self.h,json={'enabled':True,'x':1}).status_code,422)
        c.post('/api/me/memory/forget',headers=self.h,json={'all':True})
        self.assertIn(('forget',{'all':True}),mem.calls)
        self.assertEqual(c.get('/api/me/phrases',headers=self.h).json(),{'phrases':[]})
        c.post('/api/me/phrases',headers=self.h,json={'text':'多饮水'});c.delete('/api/me/phrases/p1',headers=self.h);c.post('/api/me/phrases/p1/used',headers=self.h,json={})
        self.assertEqual(mem.calls[-3:],[('add',{'text':'多饮水'}),('delete','p1'),('use','p1')])
        self.assertEqual(c.get('/api/me/phrases').status_code,401)

    def test_not_configured(self):
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver'))
        self.assertFalse(c.get('/api/bootstrap',headers=self.h).json()['doctor_memory'])
        self.assertEqual(c.get('/api/me/memory',headers=self.h).status_code,404)


class TestClipboardBootstrap(TestCase):
    setUp=_qc_tests.TestHTTP.setUp

    def test_bootstrap_provisions_clipboard_device_only_when_enabled(self):
        self.repo.ensure_clipboard_device=lambda actor:{'device_id':'dev-1'}
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',clipboard_output=True))
        self.assertEqual(c.get('/api/bootstrap',headers=self.h).json()['clipboard_output'],{'device_id':'dev-1'})
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver'))
        self.assertIsNone(c.get('/api/bootstrap',headers=self.h).json()['clipboard_output'])

    def test_bootstrap_uses_the_workspace_output_format(self):
        from unicare_scribe.rendering.formats import compile_format
        fmt=compile_format('hosp-a@1',{'name':'某院门诊 HIS','heading':'bracket'})
        seen=[]
        def ensure(actor,version=None):seen.append(version);return {'device_id':'dev-'+str(version)}
        self.repo.ensure_clipboard_device=ensure
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',clipboard_output=True,
            output_formats=({fmt.profile_version:fmt},{})))
        self.assertEqual(c.get('/api/bootstrap',headers=self.h).json()['clipboard_output'],{'device_id':'dev-None'},'unmapped workspace: default device')
        ws=next(iter(self.auth.records.values())).context.workspace_id
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',clipboard_output=True,
            output_formats=({fmt.profile_version:fmt},{str(ws):fmt.profile_version})))
        self.assertEqual(c.get('/api/bootstrap',headers=self.h).json()['clipboard_output'],{'device_id':'dev-his:hosp-a@1','format':{'id':'hosp-a@1','name':'某院门诊 HIS'}})
