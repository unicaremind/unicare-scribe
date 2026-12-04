"""HTTP trust boundaries: opaque credentials, safe errors and bounded bodies."""
from datetime import datetime,timedelta,timezone
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from fastapi.testclient import TestClient
from unicare_scribe.adapters.http.auth import BearerAuth
from unicare_scribe.adapters.http.app import create_app
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.template import resolve
from unicare_scribe.rendering.policy import compile_policy

ROOT=Path(__file__).resolve().parents[1]
TOKEN='test_doctor_'+'x'*32
GATEWAY='test_gateway_'+'y'*32


def records(now=None):
    expires=((now or datetime.now(timezone.utc))+timedelta(hours=1)).isoformat()
    workspace=str(uuid4())
    return [dict(token_sha256=sha256(TOKEN.encode()).hexdigest(),role='doctor',workspace_id=workspace,
        doctor_id=str(uuid4()),scopes=['draft:read','draft:write'],expires_at=expires),
        dict(token_sha256=sha256(GATEWAY.encode()).hexdigest(),role='gateway',workspace_id=workspace,
        service_id='asr-test',expires_at=expires)]


class FakeRepository:
    def list_devices(self,actor):
        self.actor=actor
        return []

    def read(self,actor,ident):
        raise RuntimeError('SECRET clinical contents')

    def create(self,actor,payload,template_hash):
        self.actor=actor
        return {'draft_id':str(uuid4()),'revision':1}


class TestHTTP(TestCase):
    def setUp(self):
        self.records=records();self.auth=BearerAuth(self.records);self.repo=FakeRepository()
        self.policy=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        self.app=create_app(self.repo,self.auth,templates={'outpatient_note.western_medicine@1.0.0':self.policy},allowed_origin='http://testserver')
        self.client=TestClient(self.app)
        self.headers={'Authorization':'Bearer '+TOKEN}

    def test_credentials_and_role_separation(self):
        self.assertEqual(self.client.get('/api/bootstrap').status_code,401)
        self.assertEqual(self.client.get('/api/bootstrap',headers={'Authorization':'Bearer '+GATEWAY}).status_code,403)
        self.assertEqual(self.client.post('/internal/final',headers=self.headers,json={}).status_code,403)
        good=self.client.get('/api/bootstrap',headers=self.headers)
        self.assertEqual(good.status_code,200)
        self.assertFalse(good.json()['recording_upload'])
        self.assertEqual(self.repo.actor.doctor_id,self.records[0]['doctor_id'])
        self.auth.revoke(self.records[0]['token_sha256'])
        self.assertEqual(self.client.get('/api/bootstrap',headers=self.headers).status_code,401)

    def test_expiry_and_config_digest_uniqueness(self):
        now=datetime.now(timezone.utc)
        auth=BearerAuth(records(now),clock=lambda:now+timedelta(hours=1))
        with self.assertRaises(ApplicationError) as cm:auth.authenticate('Bearer '+TOKEN,'doctor')
        self.assertEqual(cm.exception.status,401)
        with self.assertRaises(ValueError):BearerAuth([self.records[0],self.records[0]])

    def test_origin_duplicate_headers_and_safe_error(self):
        self.assertEqual(self.client.get('/api/bootstrap',headers={**self.headers,'Origin':'https://attacker.invalid'}).status_code,403)
        self.assertEqual(self.client.get('/api/bootstrap',headers=[('Authorization','Bearer '+TOKEN)]*2).status_code,401)
        error=self.client.get('/api/drafts/'+str(uuid4()),headers=self.headers)
        self.assertEqual(error.status_code,500)
        self.assertEqual(error.json(),{'error':{'code':'internal_error'}})
        self.assertEqual(error.headers['cache-control'],'no-store')
        self.assertIn("frame-ancestors 'none'",error.headers['content-security-policy'])

    def test_body_boundaries_and_forged_identity(self):
        self.assertEqual(self.client.post('/api/drafts',headers=self.headers,content='{}').status_code,415)
        self.assertEqual(self.client.post('/api/drafts',headers=self.headers,json=[]).status_code,400)
        self.assertEqual(self.client.post('/api/drafts',headers={**self.headers,'Content-Type':'application/json'},content='x'*1048577).status_code,413)
        payload=dict(request_id=str(uuid4()),template_ref='outpatient_note.western_medicine@1.0.0',visit_type='first')
        self.assertEqual(self.client.post('/api/drafts',headers=self.headers,json={**payload,'doctor_id':str(uuid4())}).status_code,422)
        self.assertEqual(self.client.post('/api/drafts',headers={**self.headers,'X-Doctor-ID':str(uuid4())},json=payload).status_code,200)
        self.assertEqual(self.repo.actor.doctor_id,self.records[0]['doctor_id'])
        payload['template_ref']='unknown'
        self.assertEqual(self.client.post('/api/drafts',headers=self.headers,json=payload).status_code,422)

    def test_static_assets_and_capture_not_exposed(self):
        for path in ('/','/assets/app.js','/assets/style.css'):
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertEqual(self.client.get('/assets/auth.py').status_code,404)
        self.assertEqual(self.client.post('/api/drafts/'+str(uuid4())+'/recordings',headers=self.headers,json={}).status_code,404)

    def test_cancel_recording_rejects_non_uuid_without_server_error(self):
        response=self.client.post('/api/drafts/'+str(uuid4())+'/cancel-recording',headers=self.headers,
            json={'recording_id':{},'base_revision':1})
        self.assertEqual(response.status_code,422)

    def test_list_drafts_authenticated_bounded_page(self):
        seen=[]
        self.repo.list_drafts=lambda actor,offset=0: seen.append((actor,offset)) or {'items':[],'next_offset':None}
        self.assertEqual(self.client.get('/api/drafts').status_code,401)
        response=self.client.get('/api/drafts?offset=50',headers=self.headers)
        self.assertEqual(response.json(),{'items':[],'next_offset':None})
        self.assertEqual(seen[0][1],50)
        self.assertEqual(seen[0][0].doctor_id,self.records[0]['doctor_id'])
        for offset in ('-1','1.5','100001','abc'):
            self.assertEqual(self.client.get('/api/drafts?offset='+offset,headers=self.headers).status_code,422)

    def test_recording_grant_routes_do_not_accept_trusted_audio(self):
        seen=[]
        self.repo.issue_capture_grant=lambda actor,ident,payload: seen.append((actor,ident,payload)) or {'state':'issued'}
        ident=str(uuid4());payload=dict(request_id=str(uuid4()),base_revision=1)
        response=self.client.post('/api/drafts/'+ident+'/recording-grants',headers=self.headers,json=payload)
        self.assertEqual(response.status_code,200)
        self.assertEqual(seen[0][0].doctor_id,self.records[0]['doctor_id'])
        for operation in ('complete-recording-grant','upload','recordings'):
            self.assertEqual(self.client.post('/api/drafts/'+ident+'/'+operation,headers=self.headers,json={}).status_code,404)
        self.assertEqual(self.client.post('/api/drafts/'+ident+'/cancel-recording-grant',headers=self.headers,json={'grant_id':{}}).status_code,422)
