"""Delayed provider replies must not bypass live access or claim the new draft version."""
import copy
from datetime import datetime,timedelta,timezone
from hashlib import sha256
from unittest import TestCase
from uuid import uuid4
from fastapi.testclient import TestClient
import _bootstrap
import test_connotation_qc as _qc_tests
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.adapters.safety.medication import MedicationCheck
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.application.external_qc import working_copy_hash


MODES=('connotation','medication','field','disposition')


class TestExternalQCReturnHTTP(TestCase):
    setUp=_qc_tests.TestHTTP.setUp

    def request_fixture(self,mode,during=lambda:None):
        fake=_qc_tests.FakeIncremental();self.qc.client.transport=fake
        if mode=='disposition':
            principal=self.auth.authenticate(self.h['Authorization'],'doctor')
            self.qc.check(principal.context,_qc_tests.DRAFT,copy.deepcopy(self.repo.snap),doc_type='emergency_note')
        def transport(path,payload):
            during()
            return fake(path,payload)
        self.qc.client.transport=transport
        med_calls=[]
        def med_transport(payload):
            med_calls.append(payload);during()
            return 200,{'rulesetVersion':'seed','reviewed':False,'findings':[dict(code='duplicate_drug',severity='warn',
                drug='氨溴索',message='synthetic confidential finding')]}
        med=MedicationCheck('http://synthetic-provider','k'*32,transport=med_transport)
        client=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',
                                    connotation_qc=self.qc,medication_check=med))
        paths={'connotation':'connotation-qc','medication':'medication-check','field':'connotation-qc/field','disposition':'connotation-qc/disposition'}
        payload=dict(base_revision=2)
        if mode=='field':payload.update(field_key='chief_complaint',fact_id=self.repo.snap['facts'][0]['fact_id'],text='咳嗽')
        if mode=='disposition':payload=dict(request_id=str(uuid4()),trace_id='trace-1',constraint_id='t1.dx',tier='T1',decision='accepted',reason_code='confirmed')
        return client,f'/api/drafts/{_qc_tests.DRAFT}/'+paths[mode],payload,fake.calls,med_calls

    def test_all_successes_are_bound_to_server_snapshot_and_live_read(self):
        for mode in MODES:
            self.setUp();client,url,payload,_,_=self.request_fixture(mode);original=copy.deepcopy(self.repo.snap)
            response=client.post(url,headers=self.h,json=payload)
            with self.subTest(mode=mode):
                self.assertEqual(response.status_code,200,response.text);report=response.json()
                for key in ('draft_id','revision','body_hash','template_hash','expires_at'):self.assertEqual(report[key],original[key])
                self.assertEqual((report['freshness'],report['current_revision'],report['advisory_only']),('current',2,True))
                self.assertEqual(self.repo.reads,2);self.assertEqual(self.repo.snap,original)
                if mode=='field':self.assertEqual(report['working_copy_hash'],working_copy_hash(payload))

    def test_semantic_only_edit_during_provider_wait_marks_old_result_stale(self):
        for mode in MODES:
            self.setUp();old_body=self.repo.snap['body_hash']
            def change():
                self.repo.snap['revision']=3;self.repo.snap['facts'][0]['temporal_context']='historical'
            client,url,payload,qc_calls,med_calls=self.request_fixture(mode,change)
            response=client.post(url,headers=self.h,json=payload)
            with self.subTest(mode=mode):
                self.assertEqual(response.status_code,200,response.text);report=response.json()
                self.assertEqual((report['revision'],report['current_revision'],report['freshness']),(2,3,'stale'))
                self.assertEqual(report['body_hash'],old_body)
                self.assertEqual(len(qc_calls)+len(med_calls),2 if mode=='disposition' else 1)

    def test_late_reply_is_not_exposed_after_draft_expiry_deletion_or_member_revocation(self):
        for mode in MODES:
            for code,status in [('draft_expired',410),('not_found',404),('forbidden',403)]:
                self.setUp();original_read=self.repo.read;blocked=[False]
                def read(actor,ident):
                    if blocked[0]:raise ApplicationError(code,status)
                    return original_read(actor,ident)
                self.repo.read=read
                client,url,payload,qc_calls,med_calls=self.request_fixture(mode,lambda:blocked.__setitem__(0,True))
                response=client.post(url,headers=self.h,json=payload)
                with self.subTest(mode=mode,code=code):
                    self.assertEqual(response.status_code,status,response.text)
                    self.assertEqual(response.json(),{'error':{'code':code}})
                    self.assertEqual(len(qc_calls)+len(med_calls),2 if mode=='disposition' else 1)

    def test_token_revoked_during_provider_wait_is_rechecked(self):
        for mode in MODES:
            self.setUp()
            client,url,payload,_,_=self.request_fixture(mode,lambda:self.auth.revoke(sha256(_qc_tests.TOKEN.encode()).hexdigest()))
            response=client.post(url,headers=self.h,json=payload)
            with self.subTest(mode=mode):
                self.assertEqual(response.status_code,401,response.text)
                self.assertEqual(response.json(),{'error':{'code':'unauthorized'}})
                self.assertEqual(self.repo.reads,1)

    def test_token_expired_during_provider_wait_is_rechecked(self):
        for mode in MODES:
            self.setUp();clock=[datetime.now(timezone.utc)];self.auth.clock=lambda:clock[0]
            client,url,payload,_,_=self.request_fixture(mode,lambda:clock.__setitem__(0,clock[0]+timedelta(hours=2)))
            response=client.post(url,headers=self.h,json=payload)
            with self.subTest(mode=mode):
                self.assertEqual(response.status_code,401,response.text)
                self.assertEqual(response.json(),{'error':{'code':'unauthorized'}})

    def test_original_report_input_and_binding_are_frozen_before_provider_wait(self):
        original=copy.deepcopy(self.repo.snap)
        def change():
            self.repo.snap['revision']=3;self.repo.snap['body_hash']='c'*64
            self.repo.snap['facts'][0]['value']['text']='后来修改的内容'
        client,url,payload,qc_calls,_=self.request_fixture('connotation',change)
        response=client.post(url,headers=self.h,json=payload);self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(qc_calls[0][1]['fields']['主诉'],original['facts'][0]['value']['text'])
        self.assertEqual(response.json()['body_hash'],original['body_hash'])
        self.assertEqual(self.qc.runs['trace-1']['binding']['body_hash'],original['body_hash'])
        self.assertEqual(response.json()['freshness'],'stale')

    def test_historical_disposition_stays_bound_to_original_report(self):
        client,url,payload,_,_=self.request_fixture('disposition')
        self.repo.snap['revision']=3
        response=client.post(url,headers=self.h,json=payload)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual((response.json()['status'],response.json()['revision'],response.json()['freshness']),('recorded',2,'stale'))
        self.assertEqual(response.json()['current_revision'],3)

    def test_reading_bootstrap_or_draft_and_invalid_requests_do_not_trigger_provider(self):
        self.client.get('/api/bootstrap',headers=self.h)
        self.client.get(f'/api/drafts/{_qc_tests.DRAFT}',headers=self.h)
        self.assertEqual(self.fake.calls,[])
        response=self.client.post(f'/api/drafts/{_qc_tests.DRAFT}/connotation-qc',headers=self.h,json=dict(base_revision=1))
        self.assertEqual(response.status_code,409);self.assertEqual(self.fake.calls,[])

    def test_no_medications_returns_bound_unchecked_result_without_external_call(self):
        self.repo.snap['facts']=[f for f in self.repo.snap['facts'] if not f['field_key'].startswith('plan.medications.')]
        client,url,payload,_,med_calls=self.request_fixture('medication')
        response=client.post(url,headers=self.h,json=payload);self.assertEqual(response.status_code,200,response.text)
        report=response.json();self.assertFalse(report['checked']);self.assertEqual(report['findings'],[])
        self.assertEqual((report['freshness'],report['advisory_only']),('current',True));self.assertEqual(med_calls,[])
