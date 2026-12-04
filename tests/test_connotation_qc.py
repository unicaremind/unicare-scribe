"""Connotation QC via meddocqc: server-side only, advisory, owner-bound dispositions, emergency template."""
from datetime import datetime,timedelta,timezone
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from fastapi.testclient import TestClient
from unicare_scribe.adapters.http.auth import BearerAuth
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.adapters.qc.meddocqc import ConnotationQC,MeddocqcClient,nine_fields
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.ports.identity import ActorContext
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.template import resolve

ROOT=Path(__file__).resolve().parents[1]
DRAFT=str(uuid4())


def fact(key,text,item=None,**extra):
    return dict(fact_id=str(uuid4()),field_key=key,item_id=item,value={'kind':'text','text':text},evidence=[],
                polarity='affirmed',certainty='stated',temporal_context='current',**extra)


def snapshot(revision=2,template_hash=None,visit='first'):
    value={'draft_id':DRAFT,'revision':revision,'visit_type':visit,'template_hash':template_hash or 'a'*64,'facts':[
        fact('chief_complaint','咳嗽三天'),fact('present_illness','咳嗽三天，无发热。'),fact('allergy','青霉素过敏'),
        fact('temperature','36.8℃'),fact('physical_exam','双肺呼吸音清'),fact('diagnosis.name','急性支气管炎'),
        fact('plan.medications.name','氨溴索','m1'),fact('plan.medications.dose','30mg','m1'),fact('plan.advice','多饮水')]}
    value['body']='；'.join(f['value']['text'] for f in value['facts'])
    value['body_hash']=sha256(value['body'].encode()).hexdigest()
    value['expires_at']='2099-01-01T00:00:00Z'
    return value


class FakeQC:
    def __init__(self):self.calls=[];self.reply=None
    def __call__(self,path,payload):
        self.calls.append((path,payload))
        if path=='/v1/qc/disposition':return 200,{'disposition_id':payload['disposition_id']}
        fields=payload['fields']
        return self.reply or (200,{'trace_id':'trace-1','clinical_status':'candidate','limitations':['relations_are_heuristic'],
            't0':{'constraints_evaluated':16,'findings':[{'constraint_id':'t0.cc.duration','tier':'T0','severity':'WARNING','defect':'D1',
                'message':'主诉缺少持续时间','evidence':[{'field':'主诉','start':0,'end':2,'quote':fields['主诉'][:2]}],'suggestion':{'kind':'backfill_slot'}}]},
            't1':{'constraints_evaluated':8,'constraints_skipped_missing_premise':3,'findings':[{'constraint_id':'t1.dx','tier':'T1','severity':'BLOCKING',
                'defect':'D3','message':'诊断与现病史不一致','evidence':[]}]}})


def actor(doctor=None):
    return ActorContext(workspace_id=str(uuid4()) if doctor is None else doctor[0],doctor_id=str(uuid4()) if doctor is None else doctor[1],scopes={'draft:read'})


class TestMapping(TestCase):
    def test_nine_fields_keep_fact_text_and_locate_facts(self):
        s=snapshot();fields,pieces=nine_fields(s)
        self.assertEqual(set(fields),{'主诉','现病史','既往史','个人病史','家族病史','体格检查','辅助检查信息','处理意见','诊断名称'})
        self.assertEqual(fields['既往史'],'过敏史：青霉素过敏')
        self.assertEqual(fields['体格检查'],'体温 36.8℃；双肺呼吸音清')
        self.assertEqual(fields['处理意见'],'多饮水；用药：氨溴索 30mg')
        self.assertEqual(fields['家族病史'],'')
        start=fields['体格检查'].index('双肺')
        self.assertTrue(any(p[0]=='体格检查' and p[1]==start and p[3]==s['facts'][4]['fact_id'] for p in pieces))


class TestService(TestCase):
    def setUp(self):
        self.fake=FakeQC();self.qc=ConnotationQC(MeddocqcClient('http://qc:8242','k',transport=self.fake),dept_code='01')
        self.doctor=actor();self.s=snapshot()

    def test_check_maps_findings_sorted_advisory_and_visit_types(self):
        out=self.qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note')
        path,payload=self.fake.calls[0]
        self.assertEqual((path,payload['document_type'],payload['visit_type'],payload['dept_code'],payload['record_version'],payload['encounter_id']),
                         ('/v1/qc/text','outpatient','initial','01','2',DRAFT))
        self.assertTrue(out['coverage_counts_reported'])
        self.assertTrue(out['advisory_only']);self.assertEqual(out['constraints_evaluated'],24);self.assertEqual(out['constraints_skipped'],3)
        self.assertEqual([f['severity'] for f in out['findings']],['BLOCKING','WARNING'])
        warn=out['findings'][1];self.assertEqual((warn['field'],warn['quote'],warn['fact_id']),('主诉','咳嗽',self.s['facts'][0]['fact_id']))
        self.assertIsNone(out['findings'][0]['field'])
        self.qc.check(self.doctor,DRAFT,snapshot(visit='follow_up'),doc_type='outpatient_note');self.assertEqual(self.fake.calls[1][1]['visit_type'],'follow_up')
        self.qc.check(self.doctor,DRAFT,self.s,doc_type='emergency_note');self.assertEqual(self.fake.calls[2][1]['visit_type'],'emergency')

    def test_failures_are_explicit_never_a_pass(self):
        for reply,code in (((503,None),'qc_unavailable'),((200,{'no':'trace'}),'qc_unavailable'),((422,None),'qc_input_too_long')):
            self.fake.reply=reply
            with self.assertRaises(ApplicationError) as e:self.qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note')
            self.assertEqual(e.exception.code,code)
        def boom(path,payload):raise OSError('down')
        qc=ConnotationQC(MeddocqcClient('http://qc','k',transport=boom))
        with self.assertRaises(ApplicationError) as e:qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note')
        self.assertEqual(e.exception.code,'qc_unavailable')

    def test_disposition_is_bound_to_owner_draft_and_known_constraint(self):
        self.qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note')
        req=dict(request_id=str(uuid4()),trace_id='trace-1',constraint_id='t0.cc.duration',tier='T0',decision='overridden',reason_code='false_positive')
        self.assertEqual(self.qc.disposition(self.doctor,DRAFT,req)['decision'],'overridden')
        self.assertEqual(self.fake.calls[-1][1]['disposition_id'],req['request_id'])
        for who,draft,change,code in ((actor(),DRAFT,{},'qc_run_expired'),(self.doctor,str(uuid4()),{},'qc_run_expired'),
                                       (self.doctor,DRAFT,{'constraint_id':'other'},'not_found'),(self.doctor,DRAFT,{'reason_code':'free text'},'invalid_contract'),
                                       (self.doctor,DRAFT,{'extra':1},'invalid_contract')):
            with self.assertRaises(ApplicationError) as e:self.qc.disposition(who,draft,{**req,**change})
            self.assertEqual(e.exception.code,code)
        clock=[0];qc=ConnotationQC(MeddocqcClient('http://qc','k',transport=self.fake),clock=lambda:clock[0])
        qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note');clock[0]=7201
        with self.assertRaises(ApplicationError) as e:qc.disposition(self.doctor,DRAFT,req)
        self.assertEqual(e.exception.code,'qc_run_expired')

    def test_live_trace_cannot_be_rebound_to_another_snapshot_or_owner(self):
        import copy
        self.qc.check(self.doctor,DRAFT,self.s,doc_type='outpatient_note')
        original=copy.deepcopy(self.qc.runs['trace-1'])
        changed={**self.s,'revision':3,'body_hash':'c'*64}
        for who,s in ((self.doctor,changed),(actor(),self.s)):
            with self.assertRaises(ApplicationError) as error:self.qc.check(who,DRAFT,s,doc_type='outpatient_note')
            self.assertEqual(error.exception.code,'qc_trace_conflict')
            self.assertEqual(self.qc.runs['trace-1'],original)


TOKEN='test_doctor_'+'x'*32


class Repo:
    def __init__(self,snap):self.snap=snap;self.reads=0
    def read(self,actor,ident):self.reads+=1;return {'snapshot':self.snap,'revision':self.snap['revision'] if self.snap else 1}
    def list_devices(self,actor):return []
    def list_drafts(self,actor,offset=0):return {'items':[{'draft_id':DRAFT,'revision':2,'expires_at':'2099-01-01T00:00:00Z','visit_type':'first','template_hash':self.emergency,'preview':None}],'next_offset':None}


class TestHTTP(TestCase):
    def setUp(self):
        expires=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
        self.auth=BearerAuth([dict(token_sha256=sha256(TOKEN.encode()).hexdigest(),role='doctor',workspace_id=str(uuid4()),
            doctor_id=str(uuid4()),scopes=['draft:read','draft:write'],expires_at=expires)])
        out=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        em=compile_policy(resolve(ROOT/'templates/base/emergency_note.western_medicine'))
        self.templates={'outpatient_note.western_medicine@1.0.0':out,'emergency_note.western_medicine@1.0.0':em}
        self.repo=Repo(snapshot(template_hash=em.template_hash));self.repo.emergency=em.template_hash
        self.fake=FakeQC();self.qc=ConnotationQC(MeddocqcClient('http://qc','k',transport=self.fake))
        self.client=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver',connotation_qc=self.qc))
        self.h={'Authorization':'Bearer '+TOKEN}

    def test_endpoints(self):
        self.assertTrue(self.client.get('/api/bootstrap',headers=self.h).json()['connotation_qc'])
        self.assertEqual(self.client.post(f'/api/drafts/{DRAFT}/connotation-qc',json={'base_revision':2}).status_code,401)
        r=self.client.post(f'/api/drafts/{DRAFT}/connotation-qc',headers=self.h,json={'base_revision':2})
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(self.fake.calls[0][1]['visit_type'],'emergency')
        self.assertNotIn('k',str(r.json().get('trace_id')))
        self.assertEqual(self.client.post(f'/api/drafts/{DRAFT}/connotation-qc',headers=self.h,json={'base_revision':1}).json()['error']['code'],'stale_revision')
        self.assertEqual(self.client.post(f'/api/drafts/{DRAFT}/connotation-qc',headers=self.h,json={'base_revision':'2'}).status_code,422)
        d=self.client.post(f'/api/drafts/{DRAFT}/connotation-qc/disposition',headers=self.h,json=dict(request_id=str(uuid4()),trace_id='trace-1',
            constraint_id='t1.dx',tier='T1',decision='accepted',reason_code='confirmed'))
        self.assertEqual((d.json()['status'],d.json()['decision']),('recorded','accepted'))
        self.assertEqual((d.json()['revision'],d.json()['freshness']),(2,'current'))
        self.assertEqual(self.client.get('/api/drafts',headers=self.h).json()['items'][0]['template_ref'],'emergency_note.western_medicine@1.0.0')
        self.repo.snap=None
        self.assertEqual(self.client.post(f'/api/drafts/{DRAFT}/connotation-qc',headers=self.h,json={'base_revision':1}).json()['error']['code'],'draft_empty')

    def test_not_configured(self):
        c=TestClient(create_app(self.repo,self.auth,templates=self.templates,allowed_origin='http://testserver'))
        self.assertFalse(c.get('/api/bootstrap',headers=self.h).json()['connotation_qc'])
        self.assertEqual(c.post(f'/api/drafts/{DRAFT}/connotation-qc',headers=self.h,json={'base_revision':2}).status_code,404)


class TestEmergencyTemplate(TestCase):
    def test_emergency_resolves_with_required_vitals_and_shared_fields(self):
        t=resolve(ROOT/'templates/base/emergency_note.western_medicine')
        self.assertEqual(t.doc_type,'emergency_note')
        for k in ('chief_complaint','present_illness','physical_exam','diagnosis','plan','temperature','blood_pressure'):self.assertIn(k,t.required_fields())
        p=compile_policy(t);o=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        self.assertNotEqual(p.template_hash,o.template_hash)
        self.assertIn(('temperature',),p.required_groups);self.assertNotIn(('temperature',),o.required_groups)
        self.assertEqual(dict(p.labels)['plan'],'处置及去向')


class FakeIncremental(FakeQC):
    def __call__(self,path,payload):
        if path!='/v1/qc/incremental':return super().__call__(path,payload)
        self.calls.append((path,payload));f=payload['fields']
        out=[]
        if '天' not in f['主诉']:
            out.append({'constraint_id':'t0.cc.missing_duration','severity':'warning','message':'主诉缺时限',
                        'evidence':[{'field':'主诉','start':0,'end':len(f['主诉']),'quote':f['主诉']}],
                        'suggestion':{'kind':'backfill_slot','options':['三天'],'target_field':'主诉'}})
        out.append({'constraint_id':'t0.exam.x','severity':'warning','message':'其他字段','evidence':[{'field':'体格检查','start':0,'end':1,'quote':'x'}]})
        return 200,{'findings':out,'trace_id':'i1','bundle_version':'b'}


class TestFieldCheck(TestCase):
    def setUp(self):
        self.fake=FakeIncremental();self.qc=ConnotationQC(MeddocqcClient('http://qc','k',transport=self.fake))
        self.s=snapshot();self.cc=self.s['facts'][0]['fact_id']

    def test_edited_text_is_checked_in_memory_and_only_that_field_is_returned(self):
        r=self.qc.field_check(DRAFT,self.s,{'base_revision':2,'field_key':'chief_complaint','text':'咳嗽','fact_id':self.cc})
        self.assertEqual(r['field'],'主诉');self.assertEqual(len(r['hints']),1)
        h=r['hints'][0];self.assertEqual((h['suggestion'],h['options'],h['target_field']),('backfill_slot',['三天'],'主诉'))
        self.assertEqual(self.fake.calls[0][1]['fields']['现病史'],'咳嗽三天，无发热。')  # context for the backfill
        self.assertEqual(self.s['facts'][0]['value']['text'],'咳嗽三天')  # snapshot untouched
        self.assertEqual(self.qc.field_check(DRAFT,self.s,{'base_revision':2,'field_key':'chief_complaint','text':'咳嗽三天','fact_id':self.cc})['hints'],[])
        self.qc.field_check(DRAFT,self.s,{'base_revision':2,'field_key':'chief_complaint','text':'头痛'})  # addition joins the field
        self.assertEqual(self.fake.calls[-1][1]['fields']['主诉'],'咳嗽三天；头痛')

    def test_rejects_bad_input(self):
        for p,code in (({'base_revision':1,'field_key':'chief_complaint','text':'x'},'stale_revision'),({'base_revision':2,'field_key':'visit_type','text':'x'},'invalid_contract'),
                       ({'base_revision':2,'field_key':'chief_complaint','text':'x'*2001},'invalid_contract'),({'base_revision':2,'field_key':'present_illness','text':'x','fact_id':self.cc},'not_found'),
                       ({'base_revision':2,'field_key':'chief_complaint','text':'x','extra':1},'invalid_contract')):
            with self.assertRaises(ApplicationError) as e:self.qc.field_check(DRAFT,self.s,p)
            self.assertEqual(e.exception.code,code)

    def test_client_streams_bounded_response_and_logs_safe_failure(self):
        import httpx
        from unittest.mock import patch
        original=httpx.Client
        class HugeBody(httpx.SyncByteStream):
            def __iter__(self):yield b'x'*2_000_001
        def client(**kwargs):
            return original(transport=httpx.MockTransport(lambda req:httpx.Response(200,stream=HugeBody())),**kwargs)
        c=MeddocqcClient('http://qc','secret-api-key')
        with patch('httpx.Client',side_effect=client):
            self.assertEqual(c._post('/v1/qc/text',{}),(502,None))
        broken=MeddocqcClient('http://qc','secret-api-key',transport=lambda path,payload:(_ for _ in ()).throw(OSError('conn refused')))
        with self.assertLogs('unicare_scribe.adapters.qc.meddocqc',level='WARNING') as cm:
            with self.assertRaises(ApplicationError) as caught:
                broken.post('/v1/qc/text',{})
        self.assertEqual(caught.exception.code,'qc_unavailable')
        joined='\n'.join(cm.output)
        self.assertIn('meddocqc_request_failed',joined)
        self.assertNotIn('secret-api-key',joined)
