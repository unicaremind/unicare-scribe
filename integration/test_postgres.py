"""Real PostgreSQL tests in per-test disposable schemas, never public tables."""
import copy
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'services/core'))
from sqlalchemy import create_engine,select,update,text,func
from unicare_scribe.adapters.persistence.schema import initialize
from unicare_scribe.adapters.persistence.postgres import PostgresRepository,DraftTransaction,digest
from unicare_scribe.adapters.persistence.workflow import PostgresWorkflow
from unicare_scribe.application.drafts import DraftService
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.ports.identity import ActorContext,GatewayContext
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.template import resolve
from unicare_scribe.rendering.policy import compile_policy

DSN=os.environ.get('SCRIBE_TEST_DATABASE_URL')


@skipUnless(DSN,'requires isolated PostgreSQL; run make integration')
class TestPostgres(TestCase):
    def setUp(self):
        self.engine=create_engine(DSN,pool_size=6,max_overflow=0,connect_args={'options':'-c statement_timeout=10000 -c lock_timeout=5000'})
        self.schema='scribe_test_'+uuid4().hex
        with self.engine.begin() as c:c.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self.cleanup_schema)
        initialize(self.engine,self.schema)
        self.repo=PostgresRepository(self.engine,self.schema,gateway_services={'asr-test'})
        self.policy=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        self.service=DraftService(PostgresWorkflow(self.repo,{self.policy.template_hash:self.policy}))
        self.actor=ActorContext(str(uuid4()),str(uuid4()),frozenset({'draft:read','draft:write'}))
        self.other=ActorContext(self.actor.workspace_id,str(uuid4()),self.actor.scopes)
        self.foreign=ActorContext(str(uuid4()),str(uuid4()),self.actor.scopes)
        with self.engine.begin() as c:
            for actor in (self.actor,self.other,self.foreign):
                c.execute(self.repo.t['memberships'].insert().values(workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,active=True))
        self.device=str(uuid4())
        with self.engine.begin() as c:c.execute(self.repo.t['devices'].insert().values(id=self.device,workspace_id=self.actor.workspace_id,doctor_id=self.actor.doctor_id,enabled=True,host_profile='single_field_semicolon',profile_version='1',max_codepoints=2000))

    def cleanup_schema(self):
        # Name generated locally in setUp, not from user input or deployment config.
        with self.engine.begin() as c:c.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        self.engine.dispose()

    def create(self):
        request=dict(request_id=str(uuid4()),template_ref='outpatient_note.western_medicine@1.0.0',visit_type='first')
        return self.repo.create(self.actor,request,self.policy.template_hash),request

    def ready(self):
        draft,_=self.create()
        s=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        for source in s['sources']:source['expires_at']=draft['expires_at']
        candidates=[]
        for n,f in enumerate(s['facts']):
            c={k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            for ev in c['evidence']:ev['draft_id']=draft['draft_id']
            c.update(candidate_id=str(n),candidate_item_key='diagnosis' if f['item_id'] else None);candidates.append(c)
        result=process_initial(draft['draft_id'],1,'test@1','first',draft['expires_at'],s['sources'],dict(base_revision=1,candidates=candidates),policy=self.policy)
        self.repo.publish_initial(self.actor,draft['draft_id'],result)
        req=dict(request_id=str(uuid4()),base_revision=2,fact_ids=[f['fact_id'] for f in result['snapshot']['facts']])
        reviewed=self.service.change(self.actor,draft['draft_id'],'review',req)
        return draft['draft_id'],reviewed

    def prepared(self):
        draft,current=self.ready()
        req=dict(request_id=str(uuid4()),revision=current['snapshot']['revision'],device_id=self.device,field_keys=['chief_complaint','diagnosis.name','plan.advice'])
        out=self.service.prepare(self.actor,draft,req)
        confirm=dict(request_id=str(uuid4()),revision=req['revision'],body_hash=current['snapshot']['body_hash'],prepared_output_id=out['prepared_output_id'],qc_run_id=current['qc']['qc_run_id'],resolutions=[])
        return draft,current,out,confirm

    def edit_request(self,current):
        f=current['snapshot']['facts'][0]
        replacement={k:copy.deepcopy(f[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement['value']['text']='咳嗽五天'
        return dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],edits=[dict(op='replace',fact_id=f['fact_id'],item_id=f['item_id'],replacement=replacement)])

    def count(self,name):
        with self.engine.connect() as c:return c.execute(select(func.count()).select_from(self.repo.t[name])).scalar_one()

    def race(self,*functions):
        barrier=Barrier(len(functions))
        def call(fn):
            barrier.wait(timeout=5)
            try:return ('ok',fn())
            except ApplicationError as e:return ('error',e.code)
        with ThreadPoolExecutor(max_workers=len(functions)) as pool:return list(pool.map(call,functions))

    def test_create_idempotency_and_changed_request(self):
        draft,request=self.create()
        self.assertEqual(self.repo.create(self.actor,request,self.policy.template_hash),draft)
        request['visit_type']='follow_up'
        with self.assertRaisesRegex(ApplicationError,'idempotency_conflict'):self.repo.create(self.actor,request,self.policy.template_hash)
        self.assertEqual(self.count('drafts'),1)

    def test_owner_workspace_and_revoked_membership(self):
        draft,_=self.ready()
        for actor in (self.other,self.foreign):
            with self.subTest(actor=actor.doctor_id),self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.read(actor,draft)
        with self.engine.begin() as c:
            t=self.repo.t['memberships'];c.execute(update(t).where(t.c.doctor_id==self.actor.doctor_id).values(active=False))
        with self.assertRaisesRegex(ApplicationError,'forbidden'):self.repo.read(self.actor,draft)

    def test_confirm_edit_race_only_one_succeeds(self):
        draft,current,_,confirmation=self.prepared();edit=self.edit_request(current)
        results=self.race(lambda:self.service.confirm(self.actor,draft,confirmation),lambda:self.service.change(self.actor,draft,'edit',edit))
        self.assertEqual([x[0] for x in results].count('ok'),1,results)
        self.assertIn(next(x[1] for x in results if x[0]=='error'),('stale_revision','confirmation_changed'))

    def test_confirm_then_explicit_edit_revokes_confirmation(self):
        draft,current,_,request=self.prepared();confirmation=self.service.confirm(self.actor,draft,request)
        self.assertEqual(self.service.confirm(self.actor,draft,request),confirmation)
        edit=self.edit_request(current)
        with self.assertRaisesRegex(ApplicationError,'confirmation_changed'):self.service.change(self.actor,draft,'edit',edit)
        edit['expected_confirmation_id']=confirmation['confirmation_id']
        result=self.service.change(self.actor,draft,'edit',edit)
        self.assertIsNone(result['confirmation_id'])
        with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,draft,request)

    def test_two_edits_cas_and_same_request_replay(self):
        draft,current=self.ready();first=self.edit_request(current);second=self.edit_request(current)
        result=self.race(lambda:self.service.change(self.actor,draft,'edit',first),lambda:self.service.change(self.actor,draft,'edit',second))
        self.assertEqual([x[0] for x in result].count('ok'),1)
        winner=first if result[0][0]=='ok' else second
        a=self.service.change(self.actor,draft,'edit',winner);b=self.service.change(self.actor,draft,'edit',winner)
        self.assertEqual(a,b);self.assertEqual(a['snapshot']['revision'],4)

    def test_transaction_rolls_back_revision_and_audit(self):
        draft,current=self.ready();before=self.count('audit_outbox');request=self.edit_request(current)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('simulated failure')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,draft,'edit',request)
        self.assertEqual(self.repo.read(self.actor,draft)['snapshot']['revision'],3)
        self.assertEqual(self.count('audit_outbox'),before)
        self.assertEqual(self.service.change(self.actor,draft,'edit',request)['snapshot']['revision'],4)

    def test_device_configuration_and_hash_tampering(self):
        draft,_,_,request=self.prepared();bad=copy.deepcopy(request);bad['body_hash']='0'*64
        with self.assertRaisesRegex(ApplicationError,'confirmation_binding_mismatch'):self.service.confirm(self.actor,draft,bad)
        with self.engine.begin() as c:
            t=self.repo.t['devices'];c.execute(update(t).where(t.c.id==self.device).values(profile_version='2'))
        with self.assertRaisesRegex(ApplicationError,'device_profile_changed'):self.service.confirm(self.actor,draft,request)

    def test_delete_purges_content_and_blocks_idempotency_replay(self):
        draft,current,_,request=self.prepared();self.service.confirm(self.actor,draft,request)
        self.repo.delete_draft(self.actor,draft)
        for name in ('draft_revisions','confirmations','prepared_outputs'):self.assertEqual(self.count(name),0)
        self.assertGreater(self.count('idempotency_records'),0)
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.service.confirm(self.actor,draft,request)
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.publish_initial(self.actor,draft,dict(snapshot=current['snapshot'],qc=current['qc']))

    def final_payload(self):
        draft,_=self.create()
        p=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['handoff']
        p.update(draft_id=draft['draft_id'],recording_id=str(uuid4()),source_id=str(uuid4()),request_id=str(uuid4()))
        self.repo.register_recording(self.actor,draft['draft_id'],**{k:p[k] for k in ('recording_id','source_id','base_revision','audio_sha256','audio_bytes','last_chunk_seq')})
        return p,GatewayContext('asr-test',self.actor.workspace_id)

    def test_final_atomic_dedup_replay_new_request_and_tamper(self):
        p,gateway=self.final_payload()
        results=self.race(lambda:self.repo.accept_final(gateway,p),lambda:self.repo.accept_final(gateway,p))
        self.assertTrue(all(r[0]=='ok' for r in results));self.assertEqual(results[0][1],results[1][1])
        self.assertEqual(self.count('jobs'),1);self.assertEqual(self.count('recording_finals'),1)
        retry=copy.deepcopy(p);retry['request_id']=str(uuid4())
        self.assertEqual(self.repo.accept_final(gateway,retry)['job_id'],results[0][1]['job_id'])
        bad=copy.deepcopy(retry);bad['request_id']=str(uuid4());bad['segments'][0]['text']='更改';bad['transcript_digest']=digest(bad['segments'])
        with self.assertRaisesRegex(ApplicationError,'idempotency_conflict'):self.repo.accept_final(gateway,bad)
        self.repo.delete_draft(self.actor,p['draft_id'])
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.accept_final(gateway,p)
        self.assertEqual(self.count('recording_finals'),0)

    def test_gateway_auth_audio_and_receipt_transaction_rollback(self):
        p,gateway=self.final_payload()
        with self.assertRaisesRegex(ApplicationError,'gateway_forbidden'):self.repo.accept_final(GatewayContext('untrusted',self.actor.workspace_id),p)
        with self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.accept_final(GatewayContext('asr-test',self.foreign.workspace_id),p)
        bad=copy.deepcopy(p);bad['audio_bytes']+=1
        with self.assertRaisesRegex(ApplicationError,'audio_mismatch'):self.repo.accept_final(gateway,bad)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('drop connection before commit')):
            with self.assertRaises(RuntimeError):self.repo.accept_final(gateway,p)
        self.assertEqual(self.count('jobs'),0);self.assertEqual(self.count('recording_finals'),0)
        self.repo.accept_final(gateway,p);self.assertEqual(self.count('jobs'),1)

    def test_expiry_and_active_input_block_mutations(self):
        draft,current=self.ready();request=self.edit_request(current)
        with self.engine.begin() as c:
            t=self.repo.t['drafts'];c.execute(update(t).where(t.c.id==draft).values(active_input=True))
        with self.assertRaisesRegex(ApplicationError,'input_active'):self.service.change(self.actor,draft,'edit',request)
        with self.engine.begin() as c:c.execute(update(t).where(t.c.id==draft).values(expires_at=func.clock_timestamp()))
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.read(self.actor,draft)

    def test_confirmation_replacement_requires_current_fence(self):
        draft,_,_,request=self.prepared();old=self.service.confirm(self.actor,draft,request)
        renewed=copy.deepcopy(request);renewed['request_id']=str(uuid4());renewed['expected_confirmation_id']=old['confirmation_id']
        new=self.service.confirm(self.actor,draft,renewed)
        self.assertNotEqual(old['confirmation_id'],new['confirmation_id'])
        with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,draft,request)
        self.assertEqual(self.count('confirmations'),2)

    def test_expired_prepared_output_cannot_confirm(self):
        draft,_,out,request=self.prepared()
        with self.engine.begin() as c:
            t=self.repo.t['prepared_outputs'];c.execute(update(t).where(t.c.id==out['prepared_output_id']).values(expires_at=func.clock_timestamp()))
        with self.assertRaisesRegex(ApplicationError,'output_expired'):self.service.confirm(self.actor,draft,request)
        self.assertEqual(self.count('confirmations'),0)

    def test_pending_recording_blocks_confirmation(self):
        draft,current,_,request=self.prepared()
        self.repo.register_recording(self.actor,draft,recording_id=str(uuid4()),source_id=str(uuid4()),base_revision=current['snapshot']['revision'],audio_sha256='0'*64,audio_bytes=16,last_chunk_seq=0)
        with self.assertRaisesRegex(ApplicationError,'processing_pending'):self.service.confirm(self.actor,draft,request)

    def test_pending_recording_still_blocks_after_edit(self):
        draft,current=self.ready()
        self.repo.register_recording(self.actor,draft,recording_id=str(uuid4()),source_id=str(uuid4()),
            base_revision=current['snapshot']['revision'],audio_sha256='0'*64,audio_bytes=16,last_chunk_seq=0)
        changed=self.service.change(self.actor,draft,'edit',self.edit_request(current))
        snap=changed['snapshot']
        output=self.service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=snap['revision'],
            device_id=self.device,field_keys=['chief_complaint']))
        request=dict(request_id=str(uuid4()),revision=snap['revision'],body_hash=snap['body_hash'],
            prepared_output_id=output['prepared_output_id'],qc_run_id=changed['qc']['qc_run_id'],resolutions=[])
        with self.assertRaisesRegex(ApplicationError,'processing_pending'):self.service.confirm(self.actor,draft,request)

    def test_expired_draft_owner_can_delete_but_other_owner_cannot(self):
        draft,_=self.ready()
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==draft).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        with self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.delete_draft(self.other,draft)
        self.assertGreater(self.count('draft_revisions'),0)
        self.repo.delete_draft(self.actor,draft)
        self.assertEqual(self.count('draft_revisions'),0)

    def test_expiry_sweep_is_bounded_and_purges_stale_active_input(self):
        expired,_=self.ready();live,_=self.ready()
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==expired).values(
                expires_at=func.clock_timestamp()-text("interval '1 second'"),active_input=True))
            m=self.repo.t['memberships'];c.execute(update(m).where(m.c.doctor_id==self.actor.doctor_id).values(active=False))
        self.assertEqual(self.repo.purge_expired(batch_size=1),1)
        self.assertEqual(self.repo.purge_expired(batch_size=1),0)
        with self.engine.connect() as c:
            r=self.repo.t['draft_revisions']
            self.assertEqual(c.execute(select(func.count()).select_from(r).where(r.c.draft_id==expired)).scalar_one(),0)
            self.assertGreater(c.execute(select(func.count()).select_from(r).where(r.c.draft_id==live)).scalar_one(),0)

    def test_initial_snapshot_must_match_selected_visit_type(self):
        original=self.repo.publish_initial
        def mismatched(actor,draft,result):
            result=copy.deepcopy(result);result['snapshot']['visit_type']='follow_up'
            return original(actor,draft,result)
        with patch.object(self.repo,'publish_initial',side_effect=mismatched):
            with self.assertRaisesRegex(ApplicationError,'visit_type_mismatch'):self.ready()
        self.assertEqual(self.count('draft_revisions'),0)

    def test_empty_snapshot_can_be_published_and_doctor_addition_is_idempotent(self):
        original=self.repo.publish_initial
        def empty(actor,draft,result):
            s=result['snapshot']
            result=process_initial(draft,1,s['release_bundle_id'],s['visit_type'],s['expires_at'],s['sources'],
                dict(base_revision=1,candidates=[]),policy=self.policy)
            return original(actor,draft,result)
        # ready()'s normal fact review cannot apply to the intentionally empty result.
        with patch.object(self.repo,'publish_initial',side_effect=empty):
            with self.assertRaisesRegex(ValueError,'unknown_fact'):self.ready()
        with self.engine.connect() as c:draft=c.execute(select(self.repo.t['drafts'].c.id)).scalar_one()
        current=self.repo.read(self.actor,draft);self.assertEqual(current['snapshot']['body'],'')
        request=dict(request_id=str(uuid4()),base_revision=2,facts=[dict(field_key='chief_complaint',item_id=None,
            value=dict(kind='text',text='医生补充主诉'),polarity='affirmed',certainty='stated',temporal_context='current')])
        a=self.service.change(self.actor,draft,'add',request);b=self.service.change(self.actor,draft,'add',request)
        self.assertEqual(a,b);self.assertEqual(a['snapshot']['revision'],3)
        self.assertEqual(a['snapshot']['facts'][0]['source'],'doctor_edited')

    def test_old_revision_job_blocks_until_explicit_cancellation(self):
        draft,current=self.ready()
        p=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['handoff']
        p.update(draft_id=draft,base_revision=current['snapshot']['revision'],recording_id=str(uuid4()),source_id=str(uuid4()),request_id=str(uuid4()))
        self.repo.register_recording(self.actor,draft,**{k:p[k] for k in ('recording_id','source_id','base_revision','audio_sha256','audio_bytes','last_chunk_seq')})
        receipt=self.repo.accept_final(GatewayContext('asr-test',self.actor.workspace_id),p)
        changed=self.service.change(self.actor,draft,'edit',self.edit_request(current))
        with self.repo.transaction(self.actor,draft) as tx:self.assertTrue(tx.processing_pending())
        with self.assertRaisesRegex(ApplicationError,'not_found'):
            self.repo.cancel_recording(self.other,draft,p['recording_id'],base_revision=changed['snapshot']['revision'])
        self.repo.cancel_recording(self.actor,draft,p['recording_id'],base_revision=changed['snapshot']['revision'])
        with self.repo.transaction(self.actor,draft) as tx:self.assertFalse(tx.processing_pending())
        with self.engine.connect() as c:
            j=self.repo.t['jobs'];self.assertEqual(c.execute(select(j.c.state).where(j.c.id==receipt['job_id'])).scalar_one(),'cancelled')

    def test_initial_job_completion_is_source_bound_and_atomic(self):
        p,gateway=self.final_payload();receipt=self.repo.accept_final(gateway,p)
        current=self.repo.read(self.actor,p['draft_id'])
        fixture=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        source=dict(source_id=p['source_id'],source_revision=p['transcript_revision'],kind='audio',
            recording_id=p['recording_id'],segments=p['segments'],expires_at=current['expires_at'])
        candidates=[]
        for n,f in enumerate(fixture['facts']):
            candidate={k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            for ev in candidate['evidence']:ev.update(draft_id=p['draft_id'],source_id=p['source_id'])
            candidate.update(candidate_id=str(n),candidate_item_key='diagnosis' if f['item_id'] else None)
            candidates.append(candidate)
        result=process_initial(p['draft_id'],1,'test@1','first',current['expires_at'],[source],
            dict(base_revision=1,candidates=candidates),policy=self.policy)
        bad=copy.deepcopy(result);bad['snapshot']['sources'][0]['segments'][0]['text']='tampered'
        with self.assertRaisesRegex(ApplicationError,'job_source_mismatch'):
            self.repo.publish_initial(self.actor,p['draft_id'],bad,job_id=receipt['job_id'])
        with patch.object(DraftTransaction,'write_revision',side_effect=RuntimeError('test rollback')):
            with self.assertRaises(RuntimeError):self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=receipt['job_id'])
        with self.engine.connect() as c:
            j=self.repo.t['jobs'];self.assertEqual(c.execute(select(j.c.state).where(j.c.id==receipt['job_id'])).scalar_one(),'pending')
        self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=receipt['job_id'])
        with self.repo.transaction(self.actor,p['draft_id']) as tx:self.assertFalse(tx.processing_pending())

    def worker_fixture(self,extract_failure=None):
        from unicare_scribe.adapters.persistence.jobs import PostgresJobs
        from unicare_scribe.application.worker import InitialWorker
        p,gateway=self.final_payload();self.repo.accept_final(gateway,p)
        fixture=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        class Extractor:
            fingerprint='c'*64
            calls=0
            def extract(inner,*,draft_id,base_revision,source):
                inner.calls+=1
                if extract_failure is not None:extract_failure()
                values=[]
                for n,fact in enumerate(fixture['facts']):
                    candidate={k:copy.deepcopy(fact[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
                    for ev in candidate['evidence']:ev.update(draft_id=draft_id,source_id=source['source_id'],source_revision=source['source_revision'])
                    candidate.update(candidate_id=str(n),candidate_item_key='diagnosis' if fact['item_id'] else None)
                    values.append(candidate)
                return dict(base_revision=base_revision,candidates=values)
        extractor=Extractor();jobs=PostgresJobs(self.repo)
        worker=InitialWorker(jobs,extractor,{self.policy.template_hash:self.policy})
        return p,worker,extractor

    def worker_result(self,worker,claim):
        batch=worker.extractor.extract(draft_id=claim['draft_id'],base_revision=1,source=claim['source'])
        return process_initial(claim['draft_id'],1,'extractor@'+worker.extractor.fingerprint,claim['visit_type'],
            claim['expires_at'],[claim['source']],batch,policy=self.policy)

    def test_worker_final_to_draft_exactly_once(self):
        p,worker,extractor=self.worker_fixture()
        self.assertEqual(worker.run_once(),'completed');self.assertEqual(worker.run_once(),'idle')
        self.assertEqual(extractor.calls,1)
        current=self.repo.read(self.actor,p['draft_id'])
        self.assertEqual(current['snapshot']['revision'],2)
        self.assertTrue(current['snapshot']['facts'])
        self.assertTrue(all(f['review_status']=='pending' for f in current['snapshot']['facts']))
        self.assertIsNone(current['confirmation_id'])
        with self.engine.connect() as c:
            j=self.repo.t['jobs'];job=c.execute(select(j)).mappings().one()
            self.assertEqual(job['state'],'completed');self.assertEqual(job['attempts'],1)
            self.assertIsNone(job['lease_token'])

    def test_worker_concurrent_claim_has_one_winner(self):
        _,worker,_=self.worker_fixture()
        results=self.race(lambda:worker.jobs.claim(worker.extractor.fingerprint),lambda:worker.jobs.claim(worker.extractor.fingerprint))
        self.assertTrue(all(r[0]=='ok' for r in results),results)
        self.assertEqual(sum(r[1] is not None for r in results),1)

    def test_worker_lease_reclaim_rejects_old_result(self):
        p,worker,_=self.worker_fixture()
        first=worker.jobs.claim(worker.extractor.fingerprint);result=self.worker_result(worker,first)
        with self.engine.begin() as c:
            j=self.repo.t['jobs'];c.execute(update(j).values(lease_until=func.clock_timestamp()-text("interval '1 second'")))
        second=worker.jobs.claim(worker.extractor.fingerprint)
        self.assertNotEqual(first['lease_token'],second['lease_token'])
        with self.assertRaisesRegex(ApplicationError,'job_lease_lost'):
            self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=first['job_id'],lease_token=first['lease_token'])
        self.assertFalse(worker.jobs.fail(first,code='model_timeout',retryable=True))
        self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=second['job_id'],lease_token=second['lease_token'])
        self.assertEqual(self.count('draft_revisions'),1)

    def test_worker_cancel_during_inference_discards_result(self):
        p,worker,extractor=self.worker_fixture()
        original=extractor.extract
        def cancel(**kwargs):
            self.repo.cancel_recording(self.actor,p['draft_id'],p['recording_id'],base_revision=1)
            return original(**kwargs)
        extractor.extract=cancel
        self.assertEqual(worker.run_once(),'lease_lost')
        self.assertEqual(self.count('draft_revisions'),0)
        self.assertEqual(worker.run_once(),'idle')

    def test_worker_delete_during_inference_discards_result(self):
        p,worker,extractor=self.worker_fixture();original=extractor.extract
        def delete(**kwargs):
            self.repo.delete_draft(self.actor,p['draft_id'])
            return original(**kwargs)
        extractor.extract=delete
        self.assertEqual(worker.run_once(),'lease_lost');self.assertEqual(self.count('draft_revisions'),0)
        self.assertEqual(self.count('jobs'),0)

    def test_worker_retry_budget_and_sanitized_error(self):
        from unicare_scribe.ports.extraction import ExtractionError
        def fail():raise ExtractionError('model_timeout',True)
        _,worker,extractor=self.worker_fixture(fail)
        for _ in range(3):
            self.assertEqual(worker.run_once(),'failed')
            with self.engine.begin() as c:
                j=self.repo.t['jobs'];c.execute(update(j).values(available_at=func.clock_timestamp()-text("interval '1 second'")))
        self.assertEqual(worker.run_once(),'idle');self.assertEqual(extractor.calls,3)
        with self.engine.connect() as c:
            record=c.execute(select(self.repo.t['jobs'])).mappings().one()
            self.assertEqual(record['state'],'failed');self.assertEqual(record['error_code'],'model_timeout')

    def test_worker_configuration_change_does_not_silently_switch_model(self):
        _,worker,_=self.worker_fixture();claim=worker.jobs.claim(worker.extractor.fingerprint)
        worker.jobs.fail(claim,code='model_timeout',retryable=True)
        with self.engine.begin() as c:
            j=self.repo.t['jobs'];c.execute(update(j).values(available_at=func.clock_timestamp()-text("interval '1 second'")))
        worker.extractor.fingerprint='d'*64
        self.assertEqual(worker.run_once(),'failed');self.assertEqual(worker.extractor.calls,0)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(select(j.c.error_code)).scalar_one(),'extractor_configuration_changed')

    def test_worker_revoked_member_cannot_receive_result(self):
        p,worker,extractor=self.worker_fixture();original=extractor.extract
        def revoke(**kwargs):
            with self.engine.begin() as c:
                m=self.repo.t['memberships'];c.execute(update(m).where(m.c.doctor_id==self.actor.doctor_id).values(active=False))
            return original(**kwargs)
        extractor.extract=revoke
        self.assertEqual(worker.run_once(),'failed');self.assertEqual(self.count('draft_revisions'),0)

    def test_worker_migration_v2_preserves_pending_final(self):
        from unicare_scribe.adapters.persistence.schema import upgrade_worker_schema
        p,gateway=self.final_payload();receipt=self.repo.accept_final(gateway,p)
        with self.engine.begin() as c:
            for column in ('attempts','lease_token','lease_until','available_at','extractor_hash','error_code'):
                c.execute(text(f'ALTER TABLE "{self.schema}".jobs DROP COLUMN {column} CASCADE'))
            c.execute(update(self.repo.t['schema_versions']).values(version=2))
        upgrade_worker_schema(self.engine,self.schema);upgrade_worker_schema(self.engine,self.schema)
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['jobs'])).mappings().one()
            self.assertEqual(row['id'],receipt['job_id']);self.assertEqual(row['attempts'],0)
            self.assertEqual(row['state'],'pending')
        self.assertEqual(self.count('recording_finals'),1)

    def test_worker_expired_lease_cannot_publish_without_reclaim(self):
        p,worker,_=self.worker_fixture();claim=worker.jobs.claim(worker.extractor.fingerprint)
        result=self.worker_result(worker,claim)
        with self.engine.begin() as c:
            j=self.repo.t['jobs'];c.execute(update(j).values(lease_until=func.clock_timestamp()-text("interval '1 second'")))
        with self.assertRaisesRegex(ApplicationError,'job_lease_lost'):
            self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=claim['job_id'],lease_token=claim['lease_token'])
        self.assertEqual(self.count('draft_revisions'),0)

    def test_worker_crashed_attempts_eventually_stop(self):
        _,worker,extractor=self.worker_fixture()
        for _ in range(3):
            self.assertFalse(worker.jobs.claim(extractor.fingerprint).get('discarded',False))
            with self.engine.begin() as c:
                j=self.repo.t['jobs'];c.execute(update(j).values(lease_until=func.clock_timestamp()-text("interval '1 second'")))
        self.assertEqual(worker.run_once(),'failed');self.assertEqual(worker.run_once(),'idle')
        self.assertEqual(extractor.calls,0)

    def test_worker_late_result_cannot_overwrite_changed_revision(self):
        p,worker,extractor=self.worker_fixture();claim=worker.jobs.claim(extractor.fingerprint)
        result=self.worker_result(worker,claim)
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==p['draft_id']).values(revision=2))
        with self.assertRaisesRegex(ApplicationError,'stale_revision'):
            self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=claim['job_id'],lease_token=claim['lease_token'])
        self.assertEqual(self.count('draft_revisions'),0)

    def test_worker_status_is_owner_scoped_and_has_no_lease_or_source(self):
        p,worker,_=self.worker_fixture()
        with self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.job_status(self.other,p['draft_id'])
        worker.run_once()
        status=self.repo.job_status(self.actor,p['draft_id'])
        self.assertEqual(set(status[0]),{'id','state','attempts','error_code'})
        self.assertEqual(status[0]['state'],'completed')

    def test_http_owner_isolation_review_and_confirmation(self):
        from datetime import datetime,timedelta,timezone
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        token='http_integration_'+'x'*32
        other_token='http_other_'+'y'*32
        records=[]
        for secret,actor in ((token,self.actor),(other_token,self.other)):
            records.append(dict(token_sha256=sha256(secret.encode()).hexdigest(),role='doctor',
                workspace_id=actor.workspace_id,doctor_id=actor.doctor_id,scopes=sorted(actor.scopes),
                expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()))
        auth=BearerAuth(records)
        app=create_app(self.repo,auth,templates={'outpatient_note.western_medicine@1.0.0':self.policy},allowed_origin='http://testserver')
        with TestClient(app) as client:
            headers={'Authorization':'Bearer '+token}
            boot=client.get('/api/bootstrap',headers=headers)
            self.assertEqual(boot.status_code,200)
            self.assertEqual(boot.json()['devices'][0]['id'],self.device)
            failed,_,_=self.failed_initial()
            recovery_url='/api/drafts/'+failed['draft_id']
            recovery=dict(request_id=str(uuid4()),base_revision=1)
            self.assertTrue(client.get(recovery_url,headers=headers).json()['initial_recovery']['available'])
            self.assertEqual(client.post(recovery_url+'/recover-initial',headers={'Authorization':'Bearer '+other_token},json=recovery).status_code,404)
            self.assertEqual(client.post(recovery_url+'/recover-initial',headers=headers,json=dict(recovery,sources=[])).status_code,422)
            recovered=client.post(recovery_url+'/recover-initial',headers=headers,json=recovery)
            self.assertEqual(recovered.status_code,200,recovered.text)
            self.assertEqual(recovered.json()['snapshot']['sources'][0]['segments'],failed['segments'])
            self.assertEqual(client.post(recovery_url+'/recover-initial',headers=headers,json=recovery).json(),recovered.json())
            assignment=dict(request_id=str(uuid4()),base_revision=2,
                evidence=recovered.json()['snapshot']['source_coverage'][0]['evidence'],field_key='chief_complaint',
                polarity='unspecified',certainty='unspecified',temporal_context='unspecified')
            self.assertEqual(client.post(recovery_url+'/assign-source',headers=headers,json=dict(assignment,value='forged')).status_code,422)
            assigned=client.post(recovery_url+'/assign-source',headers=headers,json=assignment)
            self.assertEqual(assigned.status_code,200,assigned.text)
            self.assertEqual(assigned.json()['snapshot']['facts'][0]['evidence'],[assignment['evidence']])
            med_draft,med_current,meds=self.medication_fixture()
            med_url='/api/drafts/'+med_draft
            med_request=self.medication_request(med_current,meds[0]['item_id'])
            med_request['fields'][1]['value']['text']='新测试剂量'
            med_response=client.post(med_url+'/edit-medication',headers=headers,json=med_request)
            self.assertEqual(med_response.status_code,200,med_response.text)
            delete_request=dict(request_id=str(uuid4()),base_revision=med_response.json()['snapshot']['revision'],item_id=meds[0]['item_id'])
            self.assertEqual(client.post(med_url+'/delete-medication',headers=headers,json=dict(delete_request,fact_ids=[])).status_code,422)
            med_response=client.post(med_url+'/delete-medication',headers=headers,json=delete_request)
            self.assertEqual(med_response.status_code,200,med_response.text)
            self.assertFalse(any(f['item_id']==meds[0]['item_id'] for f in med_response.json()['snapshot']['facts']))
            create_med_request=dict(request_id=str(uuid4()),base_revision=med_response.json()['snapshot']['revision'],fields=med_request['fields'])
            created_med=client.post(med_url+'/create-medication',headers=headers,json=create_med_request)
            self.assertEqual(created_med.status_code,200,created_med.text)
            self.assertEqual(client.post(med_url+'/create-medication',headers=headers,json=create_med_request).json(),created_med.json())
            self.assertEqual(client.post(med_url+'/create-medication',headers=headers,json=dict(create_med_request,item_id=meds[0]['item_id'])).status_code,422)
            undo_info=client.get(med_url,headers=headers).json()['medication_delete_undo']
            self.assertEqual(undo_info['delete_request_id'],delete_request['request_id'])
            undo_request=dict(request_id=str(uuid4()),base_revision=created_med.json()['snapshot']['revision'],delete_request_id=undo_info['delete_request_id'])
            self.assertEqual(client.post(med_url+'/undo-medication-delete',headers=headers,json=dict(undo_request,facts=undo_info['facts'])).status_code,422)
            undone=client.post(med_url+'/undo-medication-delete',headers=headers,json=undo_request)
            self.assertEqual(undone.status_code,200,undone.text)
            self.assertTrue(any(f['item_id']==meds[0]['item_id'] for f in undone.json()['snapshot']['facts']))
            draft,current=self.ready()
            url='/api/drafts/'+draft
            self.assertEqual(client.get(url,headers={'Authorization':'Bearer '+other_token}).status_code,404)
            req=self.edit_request(current)
            response=client.post(url+'/edit',headers=headers,json=req)
            self.assertEqual(response.status_code,200,response.text)
            # Replaying the same request does not create another revision.
            self.assertEqual(client.post(url+'/edit',headers=headers,json=req).json(),response.json())
            current=response.json();s=current['snapshot']
            req=dict(request_id=str(uuid4()),base_revision=s['revision'],fact_ids=[f['fact_id'] for f in s['facts']])
            response=client.post(url+'/review',headers=headers,json=req)
            self.assertEqual(response.status_code,200,response.text)
            current=response.json();s=current['snapshot']
            response=client.post(url+'/prepare',headers=headers,json=dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=list(dict.fromkeys(f['field_key'] for f in s['facts']))))
            self.assertEqual(response.status_code,200,response.text)
            prepared=response.json()
            response=client.post(url+'/confirm',headers=headers,json=dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],prepared_output_id=prepared['prepared_output_id'],qc_run_id=current['qc']['qc_run_id'],resolutions=[]))
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json()['confirmation_id'])
            self.assertEqual(client.post(url+'/review',headers=headers,json=req).status_code,200)
            # Membership revocation takes effect even for a still-valid credential.
            with self.engine.begin() as c:c.execute(update(self.repo.t['memberships']).where(self.repo.t['memberships'].c.doctor_id==self.actor.doctor_id).values(active=False))
            self.assertEqual(client.get(url,headers=headers).status_code,403)

    def failed_initial(self):
        from unicare_scribe.ports.extraction import ExtractionError
        def fail():raise ExtractionError('invalid_model_response')
        p,worker,extractor=self.worker_fixture(fail)
        self.assertEqual(worker.run_once(),'failed')
        return p,worker,extractor

    def test_initial_recovery_preserves_source_blocks_output_and_is_idempotent(self):
        from unicare_scribe.qc.f1 import mechanical_checks_passed
        p,worker,extractor=self.failed_initial();ident=p['draft_id']
        before=self.repo.read(self.actor,ident)
        self.assertTrue(before['initial_recovery']['available'])
        self.assertEqual(before['initial_recovery']['sources'][0]['segments'],p['segments'])
        req=dict(request_id=str(uuid4()),base_revision=1)
        restored=self.service.recover_initial(self.actor,ident,req)
        self.assertEqual(restored['snapshot']['revision'],2)
        self.assertEqual(restored['snapshot']['sources'],before['initial_recovery']['sources'])
        self.assertEqual(restored['snapshot']['expires_at'],before['expires_at'])
        self.assertEqual(restored['snapshot']['facts'],[])
        self.assertTrue(all(c['status']=='unassigned' for c in restored['snapshot']['source_coverage']))
        self.assertFalse(mechanical_checks_passed(restored['qc'],policy=self.policy))
        self.assertEqual(self.service.recover_initial(self.actor,ident,req),restored)
        self.assertEqual(worker.run_once(),'idle');self.assertEqual(extractor.calls,1)
        with self.repo.transaction(self.actor,ident) as tx:self.assertFalse(tx.processing_pending())
        addition=dict(request_id=str(uuid4()),base_revision=2,facts=[dict(field_key='chief_complaint',item_id=None,
            value=dict(kind='text',text='医生修复'),polarity='unspecified',certainty='unspecified',temporal_context='unspecified')])
        self.assertEqual(self.service.change(self.actor,ident,'add',addition)['snapshot']['revision'],3)
        self.assertEqual(self.service.recover_initial(self.actor,ident,req)['snapshot']['revision'],2)
        self.assertEqual(self.repo.read(self.actor,ident)['snapshot']['revision'],3)

    def test_initial_recovery_rejects_pending_and_running_jobs(self):
        p,worker,_=self.worker_fixture();req=dict(request_id=str(uuid4()),base_revision=1)
        for _ in range(2):
            self.assertFalse(self.repo.read(self.actor,p['draft_id'])['initial_recovery']['available'])
            with self.assertRaisesRegex(ApplicationError,'initial_recovery_unavailable'):
                self.service.recover_initial(self.actor,p['draft_id'],req)
            worker.jobs.claim(worker.extractor.fingerprint)
        self.assertEqual(self.count('draft_revisions'),0)

    def test_initial_recovery_fences_late_publish_and_fail(self):
        p,worker,_=self.worker_fixture();claim=worker.jobs.claim(worker.extractor.fingerprint)
        result=self.worker_result(worker,claim)
        self.assertTrue(worker.jobs.fail(claim,code='invalid_model_response',retryable=False))
        self.service.recover_initial(self.actor,p['draft_id'],dict(request_id=str(uuid4()),base_revision=1))
        with self.assertRaisesRegex(ApplicationError,'stale_revision'):
            self.repo.publish_initial(self.actor,p['draft_id'],result,job_id=claim['job_id'],lease_token=claim['lease_token'])
        self.assertFalse(worker.jobs.fail(claim,code='model_timeout',retryable=True))
        self.assertEqual(self.repo.read(self.actor,p['draft_id'])['snapshot']['facts'],[])

    def test_initial_recovery_scope_expiry_and_rollback(self):
        p,_,_=self.failed_initial();ident=p['draft_id'];req=dict(request_id=str(uuid4()),base_revision=1)
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.read(actor,ident)
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.recover_initial(actor,ident,req)
        read_only=ActorContext(self.actor.workspace_id,self.actor.doctor_id,frozenset({'draft:read'}))
        with self.assertRaisesRegex(ApplicationError,'forbidden'):self.service.recover_initial(read_only,ident,req)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.recover_initial(self.actor,ident,req)
        self.assertTrue(self.repo.read(self.actor,ident)['initial_recovery']['available'])
        self.assertEqual(self.count('draft_revisions'),0)
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==ident).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.read(self.actor,ident)
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.service.recover_initial(self.actor,ident,req)

    def test_initial_recovery_same_request_race_creates_one_revision(self):
        p,_,_=self.failed_initial();req=dict(request_id=str(uuid4()),base_revision=1)
        results=self.race(*[lambda:self.service.recover_initial(self.actor,p['draft_id'],req) for _ in range(2)])
        self.assertEqual([r[0] for r in results],['ok','ok'])
        self.assertEqual(self.count('draft_revisions'),1)

    def test_source_assignment_is_atomic_idempotent_and_owner_scoped(self):
        p,_,_=self.failed_initial();ident=p['draft_id']
        current=self.service.recover_initial(self.actor,ident,dict(request_id=str(uuid4()),base_revision=1))
        reference=current['snapshot']['source_coverage'][0]['evidence']
        req=dict(request_id=str(uuid4()),base_revision=2,evidence=reference,field_key='chief_complaint',
            polarity='unspecified',certainty='unspecified',temporal_context='unspecified')
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.change(actor,ident,'assign-source',req)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,ident,'assign-source',req)
        self.assertEqual(self.repo.read(self.actor,ident),current)
        results=self.race(*[lambda:self.service.change(self.actor,ident,'assign-source',req) for _ in range(2)])
        self.assertEqual([r[0] for r in results],['ok','ok'])
        self.assertEqual(results[0][1],results[1][1])
        result=results[0][1];fact=result['snapshot']['facts'][0]
        self.assertEqual(fact['evidence'],[reference])
        segment=next(s for s in p['segments'] if s['segment_id']==reference['segment_id'])
        self.assertEqual(fact['value']['text'],segment['text'][reference['start']:reference['end']])
        self.assertEqual(self.count('draft_revisions'),2)
        self.assertEqual(result['snapshot']['review_events'][0]['actor_id'],self.actor.doctor_id)

    def medication_fixture(self):
        draft,current=self.ready()
        fields=[dict(field_key='plan.medications.name',item_id=None,value=dict(kind='text',text='同名测试药'),
            polarity='affirmed',certainty='stated',temporal_context='planned') for _ in range(2)]
        current=self.service.change(self.actor,draft,'add',dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],facts=fields))
        meds=[f for f in current['snapshot']['facts'] if f['field_key']=='plan.medications.name']
        fields=[dict(field_key='plan.medications.dose',item_id=f['item_id'],value=dict(kind='text',text='测试剂量'),
            polarity='affirmed',certainty='stated',temporal_context='planned') for f in meds]
        current=self.service.change(self.actor,draft,'add',dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],facts=fields))
        return draft,current,meds

    def medication_request(self,current,item):
        return dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],item_id=item,
            fields=[{k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context')}
                for f in current['snapshot']['facts'] if f['item_id']==item])

    def test_medication_group_transaction_rollback_idempotency_and_isolation(self):
        draft,current,meds=self.medication_fixture();req=self.medication_request(current,meds[0]['item_id'])
        req['fields'][1]['value']['text']='修改剂量'
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.change(actor,draft,'edit-medication',req)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,draft,'edit-medication',req)
        self.assertEqual(self.repo.read(self.actor,draft),current)
        results=self.race(*[lambda:self.service.change(self.actor,draft,'edit-medication',req) for _ in range(2)])
        self.assertEqual([r[0] for r in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        saved=results[0][1]
        self.assertEqual(saved['snapshot']['revision'],current['snapshot']['revision']+1)
        self.assertEqual([f for f in saved['snapshot']['facts'] if f['item_id']!=meds[0]['item_id']],
            [f for f in current['snapshot']['facts'] if f['item_id']!=meds[0]['item_id']])
        delete=dict(request_id=str(uuid4()),base_revision=saved['snapshot']['revision'],item_id=meds[0]['item_id'])
        removed=self.service.change(self.actor,draft,'delete-medication',delete)
        self.assertFalse(any(f['item_id']==meds[0]['item_id'] for f in removed['snapshot']['facts']))
        self.assertEqual(self.service.change(self.actor,draft,'delete-medication',delete),removed)

    def test_medication_group_delete_edit_race_cannot_resurrect_group(self):
        draft,current,meds=self.medication_fixture();edit=self.medication_request(current,meds[0]['item_id'])
        edit['fields'][1]['value']['text']='修改剂量'
        delete=dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],item_id=meds[0]['item_id'])
        results=self.race(lambda:self.service.change(self.actor,draft,'edit-medication',edit),
            lambda:self.service.change(self.actor,draft,'delete-medication',delete))
        self.assertEqual([r[0] for r in results].count('ok'),1)
        self.assertEqual(next(r[1] for r in results if r[0]=='error'),'stale_revision')
        self.assertEqual(self.repo.read(self.actor,draft)['snapshot']['revision'],current['snapshot']['revision']+1)

    def test_create_medication_group_idempotency_rollback_and_owner_scope(self):
        draft,current,meds=self.medication_fixture();request=self.medication_request(current,meds[0]['item_id']);request.pop('item_id')
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.change(actor,draft,'create-medication',request)
        read_only=ActorContext(self.actor.workspace_id,self.actor.doctor_id,frozenset({'draft:read'}))
        with self.assertRaisesRegex(ApplicationError,'forbidden'):self.service.change(read_only,draft,'create-medication',request)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,draft,'create-medication',request)
        self.assertEqual(self.repo.read(self.actor,draft),current)
        results=self.race(*[lambda:self.service.change(self.actor,draft,'create-medication',request) for _ in range(2)])
        self.assertEqual([r[0] for r in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        result=results[0][1];new=result['snapshot']['facts'][len(current['snapshot']['facts']):]
        self.assertEqual(len(new),len(request['fields']));self.assertEqual(len({f['item_id'] for f in new}),1)
        self.assertNotIn(new[0]['item_id'],{m['item_id'] for m in meds})
        self.assertEqual(result['snapshot']['revision'],current['snapshot']['revision']+1)
        self.assertEqual(self.service.change(self.actor,draft,'create-medication',request),result)
        altered=copy.deepcopy(request);altered['fields'][0]['value']['text']='different'
        with self.assertRaisesRegex(ApplicationError,'idempotency_conflict'):self.service.change(self.actor,draft,'create-medication',altered)

    def test_create_medication_two_distinct_stale_requests_do_not_duplicate(self):
        draft,current,meds=self.medication_fixture();first=self.medication_request(current,meds[0]['item_id']);first.pop('item_id')
        second=copy.deepcopy(first);second['request_id']=str(uuid4())
        results=self.race(lambda:self.service.change(self.actor,draft,'create-medication',first),
            lambda:self.service.change(self.actor,draft,'create-medication',second))
        self.assertEqual([r[0] for r in results].count('ok'),1)
        self.assertEqual(next(r[1] for r in results if r[0]=='error'),'stale_revision')

    def medication_delete_fixture(self):
        draft,before,meds=self.medication_fixture()
        delete=dict(request_id=str(uuid4()),base_revision=before['snapshot']['revision'],item_id=meds[0]['item_id'])
        deleted=self.service.change(self.actor,draft,'delete-medication',delete)
        undo=dict(request_id=str(uuid4()),base_revision=deleted['snapshot']['revision'],delete_request_id=delete['request_id'])
        return draft,before,deleted,delete,undo

    def test_medication_undo_is_scoped_atomic_idempotent_and_preserves_later_work(self):
        draft,before,deleted,delete,undo=self.medication_delete_fixture()
        latest=self.repo.read(self.actor,draft)
        self.assertEqual(latest['medication_delete_undo']['delete_request_id'],delete['request_id'])
        self.assertEqual(latest['medication_delete_undo']['facts'],[f for f in before['snapshot']['facts'] if f['item_id']==delete['item_id']])
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.undo_medication_delete(actor,draft,undo)
        read_only=ActorContext(self.actor.workspace_id,self.actor.doctor_id,frozenset({'draft:read'}))
        with self.assertRaisesRegex(ApplicationError,'forbidden'):self.service.undo_medication_delete(read_only,draft,undo)
        changed=self.service.change(self.actor,draft,'edit',self.edit_request(deleted))
        undo['base_revision']=changed['snapshot']['revision']
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.undo_medication_delete(self.actor,draft,undo)
        self.assertEqual(self.repo.read(self.actor,draft)['snapshot'],changed['snapshot'])
        self.assertIn('medication_delete_undo',self.repo.read(self.actor,draft))
        result=self.service.undo_medication_delete(self.actor,draft,undo)
        self.assertEqual(self.service.undo_medication_delete(self.actor,draft,undo),result)
        self.assertEqual([f for f in result['snapshot']['facts'] if f['item_id']!=delete['item_id']],changed['snapshot']['facts'])
        self.assertNotIn('medication_delete_undo',self.repo.read(self.actor,draft))
        another=dict(undo,request_id=str(uuid4()),base_revision=result['snapshot']['revision'])
        with self.assertRaisesRegex(ApplicationError,'undo_already_applied'):self.service.undo_medication_delete(self.actor,draft,another)

    def test_medication_undo_concurrent_retry_once_and_expiry_refuses_history(self):
        draft,_,deleted,delete,undo=self.medication_delete_fixture()
        results=self.race(*[lambda:self.service.undo_medication_delete(self.actor,draft,undo) for _ in range(2)])
        self.assertEqual([r[0] for r in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        self.assertEqual(self.repo.read(self.actor,draft)['snapshot']['revision'],deleted['snapshot']['revision']+1)
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==draft).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.service.undo_medication_delete(self.actor,draft,undo)
        with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.read(self.actor,draft)

    def test_medication_undo_requires_current_confirmation_and_active_input_fence(self):
        draft,_,deleted,delete,undo=self.medication_delete_fixture()
        s=deleted['snapshot'];qc=deleted['qc']
        prepared=self.service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=list(dict.fromkeys(f['field_key'] for f in s['facts']))))
        confirmed=self.service.confirm(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],qc_run_id=qc['qc_run_id'],prepared_output_id=prepared['prepared_output_id'],resolutions=[]))
        with self.assertRaisesRegex(ApplicationError,'confirmation_changed'):self.service.undo_medication_delete(self.actor,draft,undo)
        undo['expected_confirmation_id']=confirmed['confirmation_id']
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==draft).values(active_input=True))
        with self.assertRaisesRegex(ApplicationError,'input_active'):self.service.undo_medication_delete(self.actor,draft,undo)
        with self.engine.begin() as c:c.execute(update(d).where(d.c.id==draft).values(active_input=False))
        restored=self.service.undo_medication_delete(self.actor,draft,undo)
        self.assertIsNone(restored['confirmation_id'])

    def test_list_drafts_owner_ttl_deletion_pagination_and_membership(self):
        first,request=self.create()
        self.repo.create(self.other,{**request,'request_id':str(uuid4())},self.policy.template_hash)
        self.repo.create(self.foreign,{**request,'request_id':str(uuid4())},self.policy.template_hash)
        expired,_=self.create();deleted,_=self.create()
        self.repo.delete_draft(self.actor,deleted['draft_id'])
        with self.engine.begin() as c:
            c.execute(update(self.repo.t['drafts']).where(self.repo.t['drafts'].c.id==expired['draft_id']).values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        result=self.repo.list_drafts(self.actor)
        self.assertEqual([r['draft_id'] for r in result['items']],[first['draft_id']])
        self.assertEqual(set(result['items'][0]),{'draft_id','revision','expires_at','visit_type','template_hash','preview'})
        self.assertIsNone(result['items'][0]['preview'])  # revision 1 has no snapshot yet
        for _ in range(50):self.create()
        page=self.repo.list_drafts(self.actor)
        self.assertEqual(len(page['items']),50);self.assertEqual(page['next_offset'],50)
        tail=self.repo.list_drafts(self.actor,offset=50)
        self.assertEqual(len(tail['items']),1);self.assertIsNone(tail['next_offset'])
        self.assertNotIn(tail['items'][0]['draft_id'],{r['draft_id'] for r in page['items']})
        with self.engine.begin() as c:
            c.execute(update(self.repo.t['memberships']).where(self.repo.t['memberships'].c.doctor_id==self.actor.doctor_id).values(active=False))
        with self.assertRaises(ApplicationError):self.repo.list_drafts(self.actor)

    def capture_request(self):
        return dict(request_id=str(uuid4()),base_revision=1)

    def test_capture_grant_idempotency_complete_and_owner_isolation(self):
        draft,_=self.create();ident=draft['draft_id'];request=self.capture_request()
        grant=self.repo.issue_capture_grant(self.actor,ident,request)
        self.assertEqual(grant,self.repo.issue_capture_grant(self.actor,ident,request))
        with self.repo.transaction(self.actor,ident) as tx:self.assertTrue(tx.processing_pending())
        for actor in (self.other,self.foreign):
            with self.assertRaises(ApplicationError):self.repo.cancel_capture_grant(actor,ident,grant['grant_id'])
        with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.actor,ident,self.capture_request())
        audio=dict(audio_sha256='a'*64,audio_bytes=32,last_chunk_seq=0)
        done=self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],**audio)
        self.assertEqual(done,dict(recording_id=grant['recording_id'],source_id=grant['source_id']))
        self.assertEqual(done,self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],**audio))
        with self.assertRaises(ApplicationError):
            self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],**{**audio,'audio_bytes':33})
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['recordings']).where(self.repo.t['recordings'].c.id==done['recording_id'])).mappings().one()
            self.assertEqual(row['expires_at'],datetime.fromisoformat(grant['recording_expires_at'].replace('Z','+00:00')))
            self.assertEqual(c.execute(select(func.count()).select_from(self.repo.t['jobs'])).scalar_one(),0)

    def test_capture_cancel_expiry_and_atomic_rollback(self):
        draft,_=self.create();ident=draft['draft_id'];request=self.capture_request()
        grant=self.repo.issue_capture_grant(self.actor,ident,request)
        self.assertEqual(self.repo.cancel_capture_grant(self.actor,ident,grant['grant_id']),{'status':'cancelled'})
        self.assertEqual(self.repo.cancel_capture_grant(self.actor,ident,grant['grant_id']),{'status':'cancelled'})
        with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.actor,ident,request)
        grant=self.repo.issue_capture_grant(self.actor,ident,self.capture_request())
        audio=dict(audio_sha256='a'*64,audio_bytes=32,last_chunk_seq=0)
        with patch('unicare_scribe.adapters.persistence.postgres.DraftTransaction.audit',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],**audio)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(select(func.count()).select_from(self.repo.t['recordings'])).scalar_one(),0)
        with self.repo.transaction(self.actor,ident) as tx:
            record=tx.capture_grant(grant['grant_id']);ref=dict(record['result_ref'])
            self.assertEqual(ref['state'],'issued')
            ref['expires_at']='2000-01-01T00:00:00Z';tx.update_capture_grant(record,ref)
        with self.assertRaises(ApplicationError):self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],**audio)
        self.repo.issue_capture_grant(self.actor,ident,self.capture_request())

    def test_capture_concurrent_requests_reserve_once_and_revocation(self):
        draft,_=self.create();request=self.capture_request();ident=draft['draft_id']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.repo.issue_capture_grant(self.actor,ident,request),range(2)))
        self.assertEqual(results[0],results[1])
        with self.engine.begin() as c:
            c.execute(update(self.repo.t['memberships']).where(self.repo.t['memberships'].c.doctor_id==self.actor.doctor_id).values(active=False))
        with self.assertRaises(ApplicationError):self.repo.complete_capture_grant(self.actor,ident,results[0]['grant_id'],audio_sha256='a'*64,audio_bytes=1,last_chunk_seq=0)

    def test_capture_rejects_stale_active_and_expired_draft(self):
        draft,_=self.create();ident=draft['draft_id'];t=self.repo.t['drafts']
        for values in ({'active_input':True},{'active_input':False,'revision':2},
                       {'revision':1,'expires_at':datetime.now(timezone.utc)-timedelta(seconds=1)}):
            with self.engine.begin() as c:c.execute(update(t).where(t.c.id==ident).values(**values))
            with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.actor,ident,self.capture_request())

    def test_capture_distinct_concurrent_grants_and_untrusted_fields(self):
        draft,_=self.create();ident=draft['draft_id']
        for request in ({**self.capture_request(),'doctor_id':self.other.doctor_id},
                        {'request_id':{},'base_revision':1},
                        {'request_id':str(uuid4()),'base_revision':True}):
            with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.actor,ident,request)
        reader=ActorContext(self.actor.workspace_id,self.actor.doctor_id,frozenset({'draft:read'}))
        with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(reader,ident,self.capture_request())
        def attempt(_):
            try:return self.repo.issue_capture_grant(self.actor,ident,self.capture_request())
            except ApplicationError as error:return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(attempt,range(2)))
        self.assertEqual(sum(isinstance(r,dict) for r in results),1)
        self.assertIn('processing_pending',results)
        grant=next(r for r in results if isinstance(r,dict))
        self.repo.cancel_capture_grant(self.actor,ident,grant['grant_id'])
        with self.assertRaises(ApplicationError):self.repo.complete_capture_grant(self.actor,ident,grant['grant_id'],audio_sha256='a'*64,audio_bytes=1,last_chunk_seq=0)

    def wav_fixture(self):
        import io,wave
        output=io.BytesIO()
        with wave.open(output,'wb') as stream:
            stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(16000);stream.writeframes(b'\0'*320)
        draft,_=self.create()
        grant=self.repo.issue_capture_grant(self.actor,draft['draft_id'],self.capture_request())
        return draft['draft_id'],grant,output.getvalue()

    def test_wav_storage_replay_cancel_delete_and_rollback(self):
        ident,grant,audio=self.wav_fixture()
        with patch('unicare_scribe.adapters.persistence.postgres.DraftTransaction.audit',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        self.assertEqual(self.count('recordings'),0);self.assertEqual(self.count('capture_audio'),0)
        done=self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        self.assertEqual(done,self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio))
        self.assertEqual(self.count('capture_audio'),1)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(select(self.repo.t['capture_audio'].c.content)).scalar_one(),audio)
        with self.assertRaises(ApplicationError):self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio[:-1])
        self.repo.cancel_recording(self.actor,ident,done['recording_id'],base_revision=1)
        self.assertEqual(self.count('capture_audio'),0)
        with self.assertRaises(ApplicationError):self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        ident,grant,audio=self.wav_fixture();self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        self.repo.delete_draft(self.actor,ident);self.assertEqual(self.count('capture_audio'),0)

    def test_capture_audio_expiry_cleanup_and_schema_upgrade(self):
        from unicare_scribe.adapters.persistence.schema import upgrade_capture_schema
        ident,grant,audio=self.wav_fixture();self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        with self.engine.begin() as c:c.execute(update(self.repo.t['capture_audio']).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        with self.assertRaises(ApplicationError):self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        self.assertEqual(self.repo.purge_expired_audio(),1)
        with self.engine.begin() as c:
            self.repo.t['capture_audio'].drop(c)
            c.execute(update(self.repo.t['schema_versions']).values(version=3))
        upgrade_capture_schema(self.engine,self.schema);upgrade_capture_schema(self.engine,self.schema)
        self.assertEqual(self.count('recordings'),1)
        with self.engine.connect() as c:self.assertEqual(c.execute(select(self.repo.t['schema_versions'].c.version)).scalar_one(),4)

    def test_http_wav_upload_real_storage_and_no_transcription_claim(self):
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        token='capture_integration_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        app=create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver',upload_wav=True)
        ident,grant,audio=self.wav_fixture();url=f"/api/drafts/{ident}/recording-grants/{grant['grant_id']}/audio"
        headers={'Authorization':'Bearer '+token,'Content-Type':'audio/wav','X-Audio-Sha256':sha256(audio).hexdigest()}
        with TestClient(app) as client:
            self.assertEqual(client.put(url,content=audio).status_code,401)
            bad=client.put(url,headers={**headers,'X-Audio-Sha256':'0'*64},content=audio)
            self.assertEqual(bad.status_code,422);self.assertEqual(self.count('capture_audio'),0)
            for _ in range(2):
                response=client.put(url,headers=headers,content=audio)
                self.assertEqual(response.status_code,200,response.text)
                self.assertEqual(response.json()['status'],'audio_stored');self.assertEqual(response.json()['transcription'],'not_started')
            self.assertEqual(self.count('recordings'),1);self.assertEqual(self.count('jobs'),0)
            auth.revoke(sha256(token.encode()).hexdigest())
            self.assertEqual(client.put(url,headers=headers,content=audio).status_code,401)

    def test_asr_worker_turns_stored_audio_into_one_persisted_final(self):
        from unicare_scribe.application.transcription import TranscriptionWorker
        from unicare_scribe.ports.transcription import TranscriptionError
        class ASR:
            fingerprint='test';calls=0
            def transcribe(self,audio,*,mime):
                ASR.calls+=1;assert mime=='audio/wav' and audio.startswith(b'RIFF');return '咳嗽三天。咽红。'
        ident,grant,audio=self.wav_fixture();stored=self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
        tasks=PostgresASRTasks(self.repo)
        worker=TranscriptionWorker(tasks,ASR(),service_id='asr-test')
        self.assertEqual(worker.run_once(),'completed');self.assertEqual(worker.run_once(),'idle')
        self.assertEqual(ASR.calls,1);self.assertEqual(self.count('recording_finals'),1)
        self.assertEqual(self.count('jobs'),1);self.assertEqual(self.count('capture_audio'),0)
        self.assertEqual(self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio),stored)
        ident2,grant2,audio2=self.wav_fixture();self.repo.store_capture_wav(self.actor,ident2,grant2['grant_id'],audio2)
        rogue=TranscriptionWorker(tasks,ASR(),service_id='not-registered')
        self.assertEqual(rogue.run_once(),'handoff_pending');self.assertEqual(self.count('recording_finals'),1)
        self.repo.delete_draft(self.actor,ident2);self.assertIsNone(tasks.claim('test'))

    def test_provision_member_creates_once_and_never_reactivates(self):
        ws,doc=str(uuid4()),str(uuid4())
        self.assertTrue(self.repo.provision_member(ws,doc));self.assertFalse(self.repo.provision_member(ws,doc))
        m=self.repo.t['memberships']
        with self.engine.begin() as c:c.execute(update(m).where(m.c.doctor_id==doc).values(active=False))
        self.assertFalse(self.repo.provision_member(ws,doc))
        with self.engine.connect() as c:self.assertEqual(c.execute(select(m.c.active).where(m.c.doctor_id==doc)).scalar_one(),False)


class _AppendRecordingTests:
    """补录 end to end: grant on a reviewed draft → upload → doctor keeps editing → final → worker appends.
    Attached to TestPostgres below so the schema fixtures are shared without re-running every test."""

    def append_fixture(self,extract=None):
        from unicare_scribe.adapters.persistence.jobs import PostgresJobs
        from unicare_scribe.application.worker import InitialWorker
        from unicare_scribe.ports.extraction import ExtractionError
        draft,current=self.ready();base=current['snapshot']['revision']
        grant=self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=base))
        self.assertEqual(grant['base_revision'],base)
        audio=dict(audio_sha256='b'*64,audio_bytes=64,last_chunk_seq=0)
        done=self.repo.complete_capture_grant(self.actor,draft,grant['grant_id'],**audio)
        class Extractor:
            fingerprint='d'*64;calls=[]
            def extract(inner,*,draft_id,base_revision,source):
                inner.calls.append(base_revision)
                if extract:return extract(draft_id,source)
                t=source['segments'][0]['text']
                return dict(base_revision=base_revision,candidates=[dict(candidate_id='a1',field_key='allergy',candidate_item_key=None,
                    value=dict(kind='text',text=t),polarity='affirmed',certainty='stated',temporal_context='current',
                    evidence=[dict(draft_id=draft_id,source_id=source['source_id'],source_revision=source['source_revision'],segment_id='s1',start=0,end=len(t))])])
        worker=InitialWorker(PostgresJobs(self.repo),Extractor(),{self.policy.template_hash:self.policy})
        final=dict(request_id=str(uuid4()),draft_id=draft,recording_id=done['recording_id'],source_id=done['source_id'],
            base_revision=base,transcript_revision=1,complete=True,segments=[dict(segment_id='s1',text='青霉素过敏')],**audio)
        final['transcript_digest']=digest(final['segments'])
        return draft,base,final,worker,ExtractionError

    def test_append_survives_doctor_edits_and_keeps_existing_facts(self):
        draft,base,final,worker,_=self.append_fixture()
        with self.assertRaises(ApplicationError):  # only one capture in flight
            self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=base))
        before=self.repo.read(self.actor,draft)['snapshot']
        # doctor edits while the recording is being transcribed
        edit=dict(request_id=str(uuid4()),base_revision=base,facts=[dict(field_key='past_history',item_id=None,
            value=dict(kind='text',text='高血压五年'),polarity='affirmed',certainty='stated',temporal_context='historical')])
        self.service.change(self.actor,draft,'add',edit)
        self.repo.accept_final(GatewayContext('asr-test',self.actor.workspace_id),final)
        with self.repo.transaction(self.actor,draft) as tx:self.assertTrue(tx.processing_pending())
        self.assertEqual(worker.run_once(),'completed');self.assertEqual(worker.run_once(),'idle')
        s=self.repo.read(self.actor,draft)['snapshot']
        self.assertEqual(s['revision'],base+2)
        old={f['fact_id']:f for f in before['facts']}
        for f in s['facts']:
            if f['fact_id'] in old:self.assertEqual(f['review_status'],old[f['fact_id']]['review_status'])
        self.assertIn('高血压五年',s['body']);self.assertIn('青霉素过敏',s['body'])
        self.assertEqual([f['review_status'] for f in s['facts'] if f['field_key']=='allergy'],['pending'])
        self.assertEqual(len(s['sources']),2)
        with self.repo.transaction(self.actor,draft) as tx:self.assertFalse(tx.processing_pending())
        # another append is possible afterwards
        self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=s['revision']))

    def test_append_extraction_failure_still_keeps_the_dictation(self):
        def boom(draft_id,source):raise ExtractionError('model_request_rejected',retryable=False)
        from unicare_scribe.ports.extraction import ExtractionError
        draft,base,final,worker,_=self.append_fixture(extract=boom)
        self.repo.accept_final(GatewayContext('asr-test',self.actor.workspace_id),final)
        self.assertEqual(worker.run_once(),'completed')
        s=self.repo.read(self.actor,draft)['snapshot']
        self.assertEqual(s['revision'],base+1)
        self.assertTrue(any(c['status']=='unassigned' and c['evidence']['source_id']==final['source_id'] for c in s['source_coverage']))

    def test_append_rejects_stale_grant_and_foreign_actor(self):
        draft,current=self.ready();base=current['snapshot']['revision']
        with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=base-1))
        with self.assertRaises(ApplicationError):self.repo.issue_capture_grant(self.other,draft,dict(request_id=str(uuid4()),base_revision=base))
        fresh,_=self.create()  # revision 1 initial capture still exclusive and strict
        self.repo.issue_capture_grant(self.actor,fresh['draft_id'],dict(request_id=str(uuid4()),base_revision=1))


for _name,_value in list(vars(_AppendRecordingTests).items()):
    if _name.startswith(('test_','append_')):setattr(TestPostgres,_name,_value)


class _DoctorMemoryTests:
    """个人习惯记忆 against PostgreSQL: learning from the doctor's own reviews/edits, isolation, control."""

    def memory(self):
        from unicare_scribe.adapters.memory import DoctorMemory
        m=DoctorMemory(self.engine,self.schema)
        self.addCleanup(lambda:self._drop_memory(m))
        m.initialize();return m

    def _drop_memory(self,m):
        with self.engine.begin() as c:c.execute(text(f'DROP SCHEMA IF EXISTS "{m.schema}" CASCADE'))

    def test_memory_learns_reviewed_terms_once_per_draft(self):
        m=self.memory()
        draft,reviewed=self.ready()
        req=dict(fact_ids=[f['fact_id'] for f in reviewed['snapshot']['facts']])
        m.learn(self.actor,draft,'review',req,None,reviewed['snapshot'])
        m.learn(self.actor,draft,'review',req,None,reviewed['snapshot'])  # replay does not inflate
        v=m.view(self.actor)
        self.assertEqual(v['terms'],[{'term':'考虑上呼吸道感染','drafts':1}])  # only name-like fields
        other,again=self.ready()
        m.learn(self.actor,other,'review',dict(fact_ids=[f['fact_id'] for f in again['snapshot']['facts']]),None,again['snapshot'])
        self.assertEqual(m.view(self.actor)['terms'][0]['drafts'],2)
        self.assertIn('考虑上呼吸道感染',m.asr_context(self.actor.workspace_id,self.actor.doctor_id))
        self.assertEqual(m.view(self.other)['terms'],[]);self.assertIsNone(m.asr_context(self.other.workspace_id,self.other.doctor_id))

    def test_memory_corrections_need_two_drafts_and_respect_off_and_forget(self):
        m=self.memory()
        def edit_once():
            draft,current=self.ready();s=current['snapshot']
            exam=next(f for f in s['facts'] if f['field_key']=='physical_exam')
            before=copy.deepcopy(s);before['facts']=[dict(f,source='transcribed') if f['fact_id']==exam['fact_id'] else f for f in before['facts']]
            payload=dict(edits=[dict(fact_id=exam['fact_id'],replacement=dict(field_key='physical_exam',item_id=None,value=dict(kind='text',text='咽充血')))])
            return m.learn(self.actor,draft,'edit',payload,before,None)
        self.assertEqual(edit_once(),1)
        v=m.view(self.actor);self.assertEqual(v['corrections'],[{'from':'咽红','to':'咽充血','drafts':1,'active':False}])
        self.assertNotIn('咽充血',m.asr_context(self.actor.workspace_id,self.actor.doctor_id) or '')
        edit_once();self.assertTrue(m.view(self.actor)['corrections'][0]['active'])
        self.assertIn('充血',m.asr_context(self.actor.workspace_id,self.actor.doctor_id))
        m.set_enabled(self.actor,False)
        self.assertIsNone(m.asr_context(self.actor.workspace_id,self.actor.doctor_id));self.assertEqual(edit_once(),0)
        with self.assertRaises(ApplicationError):m.set_enabled(self.actor,'no')
        m.set_enabled(self.actor,True)
        v=m.forget(self.actor,{'kind':'correction','term':'咽充血','from':'咽红'});self.assertEqual(v['corrections'],[])
        with self.assertRaises(ApplicationError):m.forget(self.actor,dict(kind='x',term='a'))
        m.forget(self.actor,{'all':True});self.assertEqual(m.view(self.actor)['terms'],[])

    def test_memory_purges_after_retention(self):
        from datetime import datetime,timedelta,timezone
        m=self.memory();draft,reviewed=self.ready()
        m.clock=lambda:datetime.now(timezone.utc)-timedelta(days=200)
        m.learn(self.actor,draft,'review',dict(fact_ids=[f['fact_id'] for f in reviewed['snapshot']['facts']]),None,reviewed['snapshot'])
        m.clock=None
        self.assertEqual(m.view(self.actor)['terms'],[])

for _name,_value in list(vars(_DoctorMemoryTests).items()):
    if _name.startswith(('test_','memory','_drop_memory')):setattr(TestPostgres,_name,_value)


class _ContinuationTests:
    """接续录音: segments after the first 60 s are granted without waiting and applied after the first draft."""

    def cont_worker(self,fail_initial=False):
        from unicare_scribe.adapters.persistence.jobs import PostgresJobs
        from unicare_scribe.application.worker import InitialWorker
        from unicare_scribe.ports.extraction import ExtractionError
        class Extractor:
            fingerprint='e'*64
            def extract(inner,*,draft_id,base_revision,source):
                t=source['segments'][0]['text']
                if fail_initial and base_revision==1:raise ExtractionError('model_request_rejected',retryable=False)
                key='allergy' if '过敏' in t else 'chief_complaint'
                return dict(base_revision=base_revision,candidates=[dict(candidate_id='c1',field_key=key,candidate_item_key=None,
                    value=dict(kind='text',text=t),polarity='affirmed',certainty='stated',temporal_context='current',
                    evidence=[dict(draft_id=draft_id,source_id=source['source_id'],source_revision=1,segment_id='s1',start=0,end=len(t))])])
        return InitialWorker(PostgresJobs(self.repo),Extractor(),{self.policy.template_hash:self.policy})

    def cont_segment(self,draft,grant,text_value,sha):
        audio=dict(audio_sha256=sha*64,audio_bytes=64,last_chunk_seq=0)
        done=self.repo.complete_capture_grant(self.actor,draft,grant['grant_id'],**audio)
        final=dict(request_id=str(uuid4()),draft_id=draft,recording_id=done['recording_id'],source_id=done['source_id'],
            base_revision=grant['base_revision'],transcript_revision=1,complete=True,segments=[dict(segment_id='s1',text=text_value)],**audio)
        final['transcript_digest']=digest(final['segments'])
        return done,final

    def cont_chain(self):
        draft=self.create()[0]['draft_id']
        g1=self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1))
        d1,f1=self.cont_segment(draft,g1,'咳嗽三天','a')
        # the doctor is still talking: next segment granted right away, before ASR of the first
        g2=self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=d1['recording_id']))
        self.assertEqual(g2['base_revision'],2)
        with self.assertRaisesRegex(ApplicationError,'recording_busy'):  # one open grant at a time
            self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=d1['recording_id']))
        d2,f2=self.cont_segment(draft,g2,'青霉素过敏','b')
        return draft,(d1,f1),(d2,f2)

    def test_continuation_applies_after_first_draft_in_any_final_order(self):
        draft,(d1,f1),(d2,f2)=self.cont_chain();gw=GatewayContext('asr-test',self.actor.workspace_id)
        self.repo.accept_final(gw,f2);self.repo.accept_final(gw,f1)  # continuation transcribed first
        jobs=self.repo.job_status(self.actor,draft)
        self.assertEqual([j['transcript'] for j in jobs],['咳嗽三天','青霉素过敏'])  # 先出原文, in dictation order
        self.assertEqual([j['kind'] for j in jobs],['initial','append'])
        worker=self.cont_worker()
        self.assertEqual(worker.run_once(),'completed')
        s=self.repo.read(self.actor,draft)['snapshot'];self.assertEqual(s['revision'],2)
        self.assertEqual([f['field_key'] for f in s['facts']],['chief_complaint'])
        self.assertEqual(worker.run_once(),'completed');self.assertEqual(worker.run_once(),'idle')
        s=self.repo.read(self.actor,draft)['snapshot'];self.assertEqual(s['revision'],3)
        self.assertEqual(sorted(f['field_key'] for f in s['facts']),['allergy','chief_complaint'])
        self.assertEqual(len(s['sources']),2)
        self.assertTrue(all('transcript' not in j for j in self.repo.job_status(self.actor,draft)))

    def test_continuation_waits_and_survives_initial_failure_via_recovery(self):
        draft,(d1,f1),(d2,f2)=self.cont_chain();gw=GatewayContext('asr-test',self.actor.workspace_id)
        self.repo.accept_final(gw,f1);self.repo.accept_final(gw,f2)
        worker=self.cont_worker(fail_initial=True)
        worker.run_once();worker.run_once()  # initial fails; continuation released and discarded
        with self.repo.transaction(self.actor,draft) as tx:rec=tx.initial_recovery()
        self.assertTrue(rec['available']);self.assertEqual([s['segments'][0]['text'] for s in rec['sources']],['咳嗽三天','青霉素过敏'])
        r=self.service.recover_initial(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1))
        self.assertEqual(len(r['snapshot']['sources']),2)  # both segments kept for the doctor

    def test_continuation_rejections(self):
        draft=self.create()[0]['draft_id']
        with self.assertRaisesRegex(ApplicationError,'continuation_unavailable'):
            self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=str(uuid4())))
        with self.assertRaisesRegex(ApplicationError,'invalid_contract'):
            self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation='x'))
        g=self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1))
        d,_=self.cont_segment(draft,g,'咳嗽','a')
        with self.assertRaises(ApplicationError):
            self.repo.issue_capture_grant(self.other,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=d['recording_id']))
        prev=d['recording_id']
        for n in range(self.repo.MAX_SEGMENTS-1):
            g=self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=prev))
            prev=self.cont_segment(draft,g,'段%d'%n,'%x'%(n%16))[0]['recording_id']
        with self.assertRaisesRegex(ApplicationError,'too_many_segments'):
            self.repo.issue_capture_grant(self.actor,draft,dict(request_id=str(uuid4()),base_revision=1,continuation=prev))


for _name,_value in list(vars(_ContinuationTests).items()):
    if _name.startswith(('test_','cont_')):setattr(TestPostgres,_name,_value)


class _PhraseTests:
    def test_phrases_are_doctor_authored_deduplicated_capped_and_private(self):
        from unicare_scribe.adapters import memory as mem
        m=self.memory()
        v=m.add_phrase(self.actor,{'text':'  心肺听诊\u0000未及异常 ','field_key':'physical_exam'})
        self.assertEqual([(p['text'],p['field_key']) for p in v['phrases']],[('心肺听诊未及异常','physical_exam')])
        m.add_phrase(self.actor,{'text':'心肺听诊未及异常','field_key':'physical_exam'})  # same → no duplicate
        v=m.add_phrase(self.actor,{'text':'多饮水，不适随诊'})
        self.assertEqual(len(v['phrases']),2)
        general=next(p for p in v['phrases'] if p['field_key'] is None)
        m.use_phrase(self.actor,general['id']);m.use_phrase(self.actor,general['id'])
        self.assertEqual(m.list_phrases(self.actor)['phrases'][0]['text'],'多饮水，不适随诊')  # most used first
        self.assertEqual(m.list_phrases(self.other)['phrases'],[])
        with self.assertRaises(ApplicationError):m.use_phrase(self.other,general['id'])
        m.delete_phrase(self.other,general['id']);self.assertEqual(len(m.list_phrases(self.actor)['phrases']),2)  # not theirs
        for bad in ({'text':''},{'text':'x'*201},{'text':'a','field_key':'temperature'},{'text':1},{'text':'a','x':1},{}):
            with self.assertRaises(ApplicationError):m.add_phrase(self.actor,bad)
        m.set_enabled(self.actor,False)  # learning off does not remove explicit phrases
        self.assertEqual(len(m.list_phrases(self.actor)['phrases']),2)
        m.forget(self.actor,{'all':True});self.assertEqual(len(m.list_phrases(self.actor)['phrases']),2)
        m.delete_phrase(self.actor,general['id']);self.assertEqual(len(m.list_phrases(self.actor)['phrases']),1)
        old=mem.MAX_PHRASES;mem.MAX_PHRASES=2
        try:
            m.add_phrase(self.actor,{'text':'b'})
            with self.assertRaisesRegex(ApplicationError,'too_many_phrases'):m.add_phrase(self.actor,{'text':'c'})
        finally:mem.MAX_PHRASES=old


for _name,_value in list(vars(_PhraseTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)


class _ClipboardTests:
    def test_clipboard_output_is_confirmed_multiline_and_idempotent_device(self):
        d1=self.repo.ensure_clipboard_device(self.actor);d2=self.repo.ensure_clipboard_device(self.actor)
        self.assertEqual(d1,d2);self.assertNotEqual(self.repo.ensure_clipboard_device(self.other),d1)
        draft,current=self.ready();s=current['snapshot']
        keys=list(dict.fromkeys(f['field_key'] for f in s['facts']))
        out=self.service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],device_id=d1['device_id'],field_keys=keys))
        self.assertEqual(out['final_utf8'],s['body']);self.assertIn('\n',out['final_utf8'])
        conf=self.service.confirm(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],
            prepared_output_id=out['prepared_output_id'],qc_run_id=current['qc']['qc_run_id'],resolutions=[]))
        self.assertEqual(conf['output_hash'],out['output_hash']);self.assertEqual(conf['host_profile'],'plain_lines')
        self.assertEqual(self.repo.read(self.actor,draft)['snapshot']['revision'],s['revision'])
        with self.assertRaises(ApplicationError):  # another doctor's clipboard device is not usable
            self.service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.repo.ensure_clipboard_device(self.other)['device_id'],field_keys=keys))


    def test_hospital_output_format_is_bound_through_confirm(self):
        from unicare_scribe.rendering.formats import compile_format
        fmt=compile_format('hosp-a@1',{'heading':'bracket','section_gap':1})
        service=DraftService(PostgresWorkflow(self.repo,{self.policy.template_hash:self.policy},{fmt.profile_version:fmt}))
        dev=self.repo.ensure_clipboard_device(self.actor,fmt.profile_version)
        self.assertNotEqual(dev,self.repo.ensure_clipboard_device(self.actor),'format device is separate')
        self.assertEqual(dev,self.repo.ensure_clipboard_device(self.actor,fmt.profile_version))
        draft,current=self.ready();s=current['snapshot']
        keys=list(dict.fromkeys(f['field_key'] for f in s['facts']))
        out=service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],device_id=dev['device_id'],field_keys=keys))
        self.assertTrue(out['final_utf8'].startswith('【'));self.assertIn('\n\n',out['final_utf8']);self.assertEqual(out['host_profile_version'],'his:hosp-a@1')
        for f in s['facts']:
            v=f['value'];self.assertIn(v['text'] if v['kind']=='text' else v['decimal']+' '+v['unit'],out['final_utf8'])
        conf=service.confirm(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],
            prepared_output_id=out['prepared_output_id'],qc_run_id=current['qc']['qc_run_id'],resolutions=[]))
        self.assertEqual(conf['output_hash'],out['output_hash']);self.assertEqual(conf['host_profile_version'],'his:hosp-a@1')
        # a workflow that no longer knows the format refuses the device instead of falling back to another layout
        with self.assertRaises(ApplicationError):
            self.service.prepare(self.actor,draft,dict(request_id=str(uuid4()),revision=s['revision'],device_id=dev['device_id'],field_keys=keys))
        with self.assertRaises(ApplicationError):self.repo.ensure_clipboard_device(self.actor,'bogus')


for _name,_value in list(vars(_ClipboardTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)


class _DurableASRTests:
    def asr_fixture(self):
        from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
        ident,grant,audio=self.wav_fixture()
        stored=self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        return PostgresASRTasks(self.repo),ident,stored['recording_id']

    def asr_payload(self,claim):
        from uuid import uuid5,NAMESPACE_URL
        segments=[{'segment_id':'s1','text':'咳嗽三天。'}]
        return dict(request_id=str(uuid5(NAMESPACE_URL,'unicare-scribe:asr-final:'+claim['recording_id'])),
            **{k:claim[k] for k in ('draft_id','recording_id','source_id','base_revision','audio_sha256','audio_bytes','last_chunk_seq')},
            transcript_revision=1,complete=True,segments=segments,transcript_digest=digest(segments))

    def expire_asr_lease(self,rid):
        t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(lease_until=func.clock_timestamp()-text("interval '1 second'")))

    def test_asr_parallel_claim_has_one_owner(self):
        tasks,ident,rid=self.asr_fixture()
        results=self.race(lambda:tasks.claim('p'),lambda:tasks.claim('p'))
        claims=[x[1] for x in results if x[0]=='ok' and x[1] is not None]
        self.assertEqual(len(claims),1,results)
        self.assertEqual(claims[0]['doctor_id'],self.actor.doctor_id)
        self.assertEqual(self.count('asr_attempts'),1)
        self.assertIsNone(tasks.dispatch(claims[0],'术语'))
        with self.assertRaisesRegex(ApplicationError,'asr_already_dispatched'):tasks.dispatch(claims[0],None)

    def test_asr_crash_before_dispatch_reclaims_but_after_dispatch_is_unknown(self):
        tasks,ident,rid=self.asr_fixture();old=tasks.claim('p')
        self.expire_asr_lease(rid);new=tasks.claim('p')
        self.assertNotEqual(old['lease_token'],new['lease_token'])
        with self.assertRaisesRegex(ApplicationError,'asr_lease_lost'):tasks.dispatch(old,None)
        tasks.dispatch(new,None);self.expire_asr_lease(rid)
        self.assertIsNone(tasks.claim('p'))
        status=self.repo.asr_status(self.actor,ident)[0]
        self.assertEqual((status['state'],status['attempts']),('unknown',1))
        self.assertIsNone(tasks.claim('p'))
        with self.assertRaises(ApplicationError):tasks.save_result(new,self.asr_payload(new))

    def test_asr_safe_retries_keep_budget_and_context_across_instances(self):
        from unicare_scribe.ports.transcription import TranscriptionError
        from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
        tasks,ident,rid=self.asr_fixture();t=self.repo.t['asr_tasks']
        memory=self.memory()
        with self.engine.begin() as c:memory._bump(c,self.actor,ident,'term','固定词')
        expected=memory.asr_context(self.actor.workspace_id,self.actor.doctor_id)
        for attempt in range(3):
            tasks=PostgresASRTasks(self.repo,memory=memory)
            claim=tasks.claim('p',max_attempts=3 if attempt==0 else 10)
            self.assertEqual(tasks.dispatch(claim,'固定词' if attempt==0 else '不应采用'),expected)
            result=tasks.fail(claim,TranscriptionError('asr_unavailable',True,outcome='rejected'),max_attempts=10)
            self.assertEqual(result,'queued' if attempt<2 else 'failed')
            with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(available_at=func.clock_timestamp()))
        self.assertIsNone(tasks.claim('p',max_attempts=10))
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],3)

    def test_asr_timeout_unknown_not_eligible_for_retry(self):
        from unicare_scribe.ports.transcription import TranscriptionError
        tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,None)
        self.assertEqual(tasks.fail(claim,TranscriptionError('asr_timeout',True),max_attempts=3),'unknown')
        self.assertIsNone(tasks.claim('p'))
        with self.repo.transaction(self.actor,ident) as tx:self.assertTrue(tx.processing_pending())
        self.repo.cancel_recording(self.actor,ident,rid,base_revision=1)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['state'],'cancelled')

    def test_asr_saved_result_survives_restart_and_atomic_handoff_failure(self):
        tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,None)
        payload=self.asr_payload(claim);tasks.save_result(claim,payload)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('db failure')):
            with self.assertRaises(RuntimeError):tasks.handoff(claim,'asr-test')
        self.assertEqual(self.count('recording_finals'),0);self.assertEqual(self.count('jobs'),0)
        self.assertEqual(self.count('capture_audio'),1)
        self.expire_asr_lease(rid)
        recovered=tasks.claim('a-different-model')
        self.assertEqual(recovered['state'],'result_ready')
        self.assertEqual(recovered['result'],payload)
        receipt=tasks.handoff(recovered,'asr-test')
        self.assertEqual(self.repo.accept_final(GatewayContext('asr-test',self.actor.workspace_id),payload),receipt)
        self.assertEqual(self.count('jobs'),1);self.assertEqual(self.count('asr_attempts'),1)
        self.assertEqual(self.count('capture_audio'),0)
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertEqual(row['state'],'completed');self.assertIsNone(row['result']);self.assertIsNone(row['context'])

    def test_asr_cancel_delete_expiry_and_revocation_fence_late_result(self):
        for action in ('cancel','delete','expire','revoke'):
            with self.subTest(action=action):
                # Restore membership only in this synthetic fixture between subcases.
                with self.engine.begin() as c:c.execute(update(self.repo.t['memberships']).values(active=True))
                tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,None)
                payload=self.asr_payload(claim);tasks.save_result(claim,payload)
                if action=='cancel':self.repo.cancel_recording(self.actor,ident,rid,base_revision=1)
                elif action=='delete':self.repo.delete_draft(self.actor,ident)
                elif action=='expire':
                    with self.engine.begin() as c:c.execute(update(self.repo.t['recordings']).where(self.repo.t['recordings'].c.id==rid).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
                    self.repo.purge_expired_audio()
                else:
                    with self.engine.begin() as c:c.execute(update(self.repo.t['memberships']).where(self.repo.t['memberships'].c.doctor_id==self.actor.doctor_id).values(active=False))
                with self.assertRaises(ApplicationError):tasks.handoff(claim,'asr-test')
                self.assertEqual(self.count('recording_finals'),0)
                if action!='delete' and action!='revoke':
                    with self.engine.connect() as c:
                        row=c.execute(select(self.repo.t['asr_tasks']).where(self.repo.t['asr_tasks'].c.recording_id==rid)).mappings().one()
                        self.assertIsNone(row['result']);self.assertIsNone(row['context'])

    def test_asr_status_is_owner_scoped_without_payload_or_lease(self):
        tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,'机密测试词')
        for actor in (self.other,self.foreign):
            with self.assertRaises(ApplicationError):self.repo.asr_status(actor,ident)
        status=self.repo.asr_status(self.actor,ident)[0]
        self.assertEqual(set(status),{'recording_id','state','attempts','error_code','can_retry','can_cancel'})
        self.assertNotIn('机密测试词',json.dumps(status,ensure_ascii=False))

    def test_asr_no_unleased_final_and_no_configuration_switch(self):
        tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,None)
        with self.assertRaisesRegex(ApplicationError,'asr_lease_lost'):
            self.repo.accept_final(GatewayContext('asr-test',self.actor.workspace_id),self.asr_payload(claim))
        # A definitely unexecuted failure may be retried, but not using another provider.
        from unicare_scribe.ports.transcription import TranscriptionError
        tasks.fail(claim,TranscriptionError('asr_unavailable',True,outcome='not_dispatched'),max_attempts=3)
        with self.engine.begin() as c:c.execute(update(self.repo.t['asr_tasks']).values(available_at=func.clock_timestamp()))
        self.assertIsNone(tasks.claim('changed'))
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['error_code'],'asr_configuration_changed')

    def test_asr_v4_migration_marks_old_audio_unknown_and_is_idempotent(self):
        from unicare_scribe.adapters.persistence.schema import upgrade_asr_schema
        tasks,ident,rid=self.asr_fixture()
        with self.engine.begin() as c:
            self.repo.t['asr_attempts'].drop(c);self.repo.t['asr_tasks'].drop(c)
            c.execute(update(self.repo.t['schema_versions']).values(version=4))
        upgrade_asr_schema(self.engine,self.schema);upgrade_asr_schema(self.engine,self.schema)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['state'],'unknown')
        self.assertIsNone(tasks.claim('p'));self.assertEqual(self.count('capture_audio'),1)
        with self.engine.connect() as c:self.assertEqual(c.execute(select(self.repo.t['schema_versions'].c.version)).scalar_one(),5)


for _name,_value in list(vars(_DurableASRTests).items()):
    if not _name.startswith('__'):setattr(TestPostgres,_name,_value)


class _ASRBoundaryTests:
    def test_asr_result_save_replay_and_tamper_rejection(self):
        tasks,ident,rid=self.asr_fixture();claim=tasks.claim('p');tasks.dispatch(claim,None)
        payload=self.asr_payload(claim)
        bad=copy.deepcopy(payload);bad['audio_sha256']='0'*64
        with self.assertRaisesRegex(ApplicationError,'asr_result_mismatch'):tasks.save_result(claim,bad)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['state'],'running')
        tasks.save_result(claim,payload);tasks.save_result(claim,payload)
        bad=copy.deepcopy(payload);bad['segments'][0]['text']='错误覆盖';bad['transcript_digest']=digest(bad['segments'])
        with self.assertRaisesRegex(ApplicationError,'asr_result_mismatch'):tasks.save_result(claim,bad)
        self.assertEqual(tasks.handoff(claim,'asr-test')['status'],'persisted')

    def test_asr_status_http_and_consumed_upload_replay_after_audio_expiry(self):
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
        ident,grant,audio=self.wav_fixture()
        done=self.repo.store_capture_wav(self.actor,ident,grant['grant_id'],audio)
        tasks=PostgresASRTasks(self.repo);claim=tasks.claim('p');tasks.dispatch(claim,None)
        tasks.save_result(claim,self.asr_payload(claim));tasks.handoff(claim,'asr-test')
        with self.engine.begin() as c:c.execute(update(self.repo.t['recordings']).where(self.repo.t['recordings'].c.id==done['recording_id']).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        token='asr_boundary_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        app=create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver',upload_wav=True)
        with TestClient(app) as client:
            url=f'/api/drafts/{ident}/asr-tasks';headers={'Authorization':'Bearer '+token}
            self.assertEqual(client.get(url).status_code,401)
            status=client.get(url,headers=headers)
            self.assertEqual(status.status_code,200);self.assertEqual(status.json()[0]['state'],'completed')
            from unicare_scribe.contracts import parse
            parse('handoff','ASRTaskStatus',status.json()[0])
            response=client.put(f'/api/drafts/{ident}/recording-grants/{grant["grant_id"]}/audio',
                headers={**headers,'Content-Type':'audio/wav','X-Audio-Sha256':sha256(audio).hexdigest()},content=audio)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['transcription'],'completed');self.assertEqual(response.json()['status'],'source_accepted')
            self.assertEqual(self.count('capture_audio'),0);self.assertEqual(self.count('jobs'),1)
            self.repo.delete_draft(self.actor,ident)
            self.assertEqual(client.get(url,headers=headers).status_code,410)


for _name,_value in list(vars(_ASRBoundaryTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _ASRResolutionTests:
    def unknown_asr(self):
        from unicare_scribe.ports.transcription import TranscriptionError
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory()
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','原始上下文')
        claim=tasks.claim('p');tasks.dispatch(claim,None)
        tasks.fail(claim,TranscriptionError('asr_timeout'),max_attempts=3)
        request=dict(request_id=str(uuid4()),base_revision=self.repo.read(self.actor,ident)['revision'],
            recording_id=rid,expected_state='unknown',expected_attempts=1,action='retry',acknowledged=True)
        return tasks,ident,rid,claim,request

    def test_asr_explicit_retry_preserves_budget_context_history_and_fences_old_result(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        self.assertTrue(self.repo.asr_status(self.actor,ident)[0]['can_retry'])
        accepted=self.repo.resolve_asr(self.actor,ident,request)
        self.assertEqual(self.repo.resolve_asr(self.actor,ident,request),accepted)
        with self.assertRaises(ApplicationError):self.repo.resolve_asr(self.actor,ident,{**request,'request_id':str(uuid4())})
        claim=tasks.claim('p',max_attempts=10)
        self.assertEqual(tasks.dispatch(claim,'新上下文'),tasks.memory.asr_context(self.actor.workspace_id,self.actor.doctor_id))
        with self.assertRaises(ApplicationError):tasks.save_result(old,self.asr_payload(old))
        self.assertEqual(self.repo.resolve_asr(self.actor,ident,request),accepted)
        with self.engine.begin() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertEqual(row['max_attempts'],3);self.assertEqual(row['attempts'],2)
            outcomes=c.execute(select(self.repo.t['asr_attempts'].c.outcome)).scalars().all()
            self.assertCountEqual(outcomes,['unknown','may_have_sent'])
        tasks.save_result(claim,self.asr_payload(claim));tasks.handoff(claim,'asr-test')
        self.assertEqual(self.count('jobs'),1)

    def test_asr_resolution_authorization_confirmation_and_expiry(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        for actor in (self.other,self.foreign):
            with self.assertRaises(ApplicationError):self.repo.resolve_asr(actor,ident,request)
        from unicare_scribe.contracts import ContractError
        with self.assertRaises(ContractError):self.repo.resolve_asr(self.actor,ident,{**request,'acknowledged':False})
        for changes in ({'expected_attempts':0},{'base_revision':999},{'expected_confirmation_id':str(uuid4())}):
            with self.assertRaises(ApplicationError):self.repo.resolve_asr(self.actor,ident,{**request,**changes})
        r=self.repo.t['recordings']
        with self.engine.begin() as c:c.execute(update(r).where(r.c.id==rid).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
        self.assertFalse(self.repo.asr_status(self.actor,ident)[0]['can_retry'])
        with self.assertRaises(ApplicationError):self.repo.resolve_asr(self.actor,ident,request)
        cancel={**request,'action':'cancel'}
        self.repo.resolve_asr(self.actor,ident,cancel)
        self.assertEqual(self.count('capture_audio'),0)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['state'],'cancelled')
        self.assertEqual(self.repo.resolve_asr(self.actor,ident,cancel)['action'],'cancel')
        self.assertIsNone(tasks.claim('p'))

    def test_asr_explicit_retry_never_resets_budget_or_guesses_legacy_budget(self):
        tasks,ident,rid,old,request=self.unknown_asr();t=self.repo.t['asr_tasks']
        for budget in (1,None):
            with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(max_attempts=budget))
            self.assertFalse(self.repo.asr_status(self.actor,ident)[0]['can_retry'])
            with self.assertRaises(ApplicationError):self.repo.resolve_asr(self.actor,ident,request)
        with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(max_attempts=3))
        results=self.race(lambda:self.repo.resolve_asr(self.actor,ident,request),
            lambda:self.repo.resolve_asr(self.actor,ident,{**request,'request_id':str(uuid4())}))
        self.assertEqual(sum(x[0]=='ok' for x in results),1)

for _name,_value in list(vars(_ASRResolutionTests).items()):
    if _name.startswith('test_') or _name=='unknown_asr':setattr(TestPostgres,_name,_value)

class _ASRResolutionHTTPTests:
    def test_asr_resolution_http_contract_and_scope(self):
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        tasks,ident,rid,old,payload=self.unknown_asr()
        token='asr_resolve_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        app=create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver')
        with TestClient(app) as client:
            url=f'/api/drafts/{ident}/resolve-asr';headers={'Authorization':'Bearer '+token}
            self.assertEqual(client.post(url,json=payload).status_code,401)
            self.assertEqual(client.post(url,json={**payload,'acknowledged':False},headers=headers).status_code,422)
            response=client.post(url,json=payload,headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(client.post(url,json=payload,headers=headers).json(),response.json())
            self.assertEqual(client.get(f'/api/drafts/{ident}',headers=headers).json()['asr_tasks'][0]['state'],'queued')
            changed=client.post(url,json={**payload,'request_id':str(uuid4())},headers=headers)
            self.assertEqual(changed.status_code,409)
            self.assertEqual(changed.json()['error']['code'],'asr_state_changed')

    def test_asr_cancel_running_fences_late_result_and_cleans_context(self):
        tasks,ident,rid=self.asr_fixture();old=tasks.claim('p');tasks.dispatch(old,'临床上下文')
        payload=dict(request_id=str(uuid4()),base_revision=self.repo.read(self.actor,ident)['revision'],recording_id=rid,
            expected_state='running',expected_attempts=1,action='cancel',acknowledged=True)
        self.repo.resolve_asr(self.actor,ident,payload)
        with self.assertRaises(ApplicationError):tasks.save_result(old,self.asr_payload(old))
        self.assertEqual(self.count('jobs'),0);self.assertEqual(self.count('capture_audio'),0)
        with self.engine.begin() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertIsNone(row['context']);self.assertIsNone(row['lease_token'])
            self.assertEqual(c.execute(select(self.repo.t['asr_attempts'].c.outcome)).scalar_one(),'cancelled')

for _name,_value in list(vars(_ASRResolutionHTTPTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)


class _ASRSchedulingTests:
    def test_asr_active_input_backlog_does_not_starve_later_recording(self):
        # More than the claim scan limit: every earlier recording is temporarily fenced.
        blocked=[]
        for _ in range(21):
            tasks,ident,rid=self.asr_fixture();blocked.append((ident,rid))
        d=self.repo.t['drafts'];t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:
            c.execute(update(d).where(d.c.id.in_([i for i,r in blocked])).values(active_input=True))
            c.execute(update(t).where(t.c.recording_id.in_([r for i,r in blocked])).values(
                available_at=func.clock_timestamp()-text("interval '1 minute'")))
        tasks,ident,rid=self.asr_fixture()
        claim=tasks.claim('p')
        self.assertIsNotNone(claim);self.assertEqual(claim['recording_id'],rid)
        self.assertIsNone(tasks.claim('p'))
        with self.engine.begin() as c:
            self.assertEqual(c.execute(select(func.count()).select_from(t).where(
                t.c.recording_id.in_([r for i,r in blocked]),t.c.state=='queued',t.c.attempts==0)).scalar_one(),21)
            c.execute(update(d).where(d.c.id==blocked[0][0]).values(active_input=False))
        recovered=tasks.claim('p')
        self.assertEqual(recovered['recording_id'],blocked[0][1])
        # Eligibility is rechecked under the draft lock before a provider dispatch.
        with self.engine.begin() as c:c.execute(update(d).where(d.c.id==blocked[0][0]).values(active_input=True))
        with self.assertRaisesRegex(ApplicationError,'input_active'):tasks.dispatch(recovered,None)
        self.assertEqual(self.repo.asr_status(self.actor,blocked[0][0])[0]['attempts'],0)

for _name,_value in list(vars(_ASRSchedulingTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)


class _MemoryRetentionBoundaryTests:
    def test_memory_context_excludes_expired_without_view_or_cleanup(self):
        from unicare_scribe.adapters.memory import RETENTION
        m=self.memory();now=datetime.now(timezone.utc);m.clock=lambda:now
        with self.engine.begin() as c:
            for term,age,kind in [('过期术语',RETENTION+timedelta(seconds=1),'term'),
                                  ('边界纠正',RETENTION,'correction'),
                                  ('有效术语',RETENTION-timedelta(seconds=1),'term')]:
                c.execute(m.items.insert().values(workspace_id=self.actor.workspace_id,doctor_id=self.actor.doctor_id,
                    kind=kind,term=term,source='旧写法' if kind=='correction' else '',drafts=3,
                    last_draft=str(uuid4()),last_seen=now-age))
        context=m.asr_context(self.actor.workspace_id,self.actor.doctor_id)
        self.assertIn('有效术语',context);self.assertNotIn('过期术语',context);self.assertNotIn('边界纠正',context)
        with self.engine.connect() as c:self.assertEqual(c.execute(select(func.count()).select_from(m.items)).scalar_one(),3)
        self.assertIsNone(m.asr_context(self.other.workspace_id,self.other.doctor_id))
        m.set_enabled(self.actor,False)
        self.assertIsNone(m.asr_context(self.actor.workspace_id,self.actor.doctor_id))

    def test_memory_expired_correction_restarts_evidence_count(self):
        from unicare_scribe.adapters.memory import RETENTION
        m=self.memory();now=datetime.now(timezone.utc);m.clock=lambda:now
        with self.engine.begin() as c:
            c.execute(m.items.insert().values(workspace_id=self.actor.workspace_id,doctor_id=self.actor.doctor_id,
                kind='correction',term='咽充血',source='咽红',drafts=9,last_draft=str(uuid4()),last_seen=now-RETENTION))
        draft=str(uuid4())
        before={'facts':[{'fact_id':'f','source':'transcribed','field_key':'physical_exam','value':{'kind':'text','text':'咽红'}}]}
        payload={'edits':[{'fact_id':'f','replacement':{'value':{'kind':'text','text':'咽充血'}}}]}
        m.learn(self.actor,draft,'edit',payload,before,None)
        row=m.view(self.actor)['corrections'][0]
        self.assertEqual(row['drafts'],1);self.assertFalse(row['active'])
        self.assertIsNone(m.asr_context(self.actor.workspace_id,self.actor.doctor_id))
        m.learn(self.actor,draft,'edit',payload,before,None)
        self.assertEqual(m.view(self.actor)['corrections'][0]['drafts'],1)
        m.learn(self.actor,str(uuid4()),'edit',payload,before,None)
        self.assertEqual(m.view(self.actor)['corrections'][0]['drafts'],2)
        self.assertIn('咽充血',m.asr_context(self.actor.workspace_id,self.actor.doctor_id))

for _name,_value in list(vars(_MemoryRetentionBoundaryTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryControlConcurrencyTests:
    def test_memory_disable_waits_for_learning_then_blocks_new_learning(self):
        from threading import Event
        from concurrent.futures import TimeoutError
        m=self.memory();entered=Event();release=Event();control_entered=Event()
        draft=str(uuid4());after={'facts':[{'fact_id':'f','field_key':'diagnosis.name','value':{'kind':'text','text':'合成术语'}}]}
        payload={'fact_ids':['f']};bump=m._bump;lock=m._lock
        def paused_bump(*args,**kwargs):
            entered.set()
            if not release.wait(3):raise AssertionError('learning test timed out')
            return bump(*args,**kwargs)
        def observed_lock(*args,**kwargs):
            if entered.is_set():control_entered.set()
            return lock(*args,**kwargs)
        with patch.object(m,'_bump',side_effect=paused_bump),patch.object(m,'_lock',side_effect=observed_lock),ThreadPoolExecutor(max_workers=2) as pool:
            learning=pool.submit(m.learn,self.actor,draft,'review',payload,None,after)
            try:
                self.assertTrue(entered.wait(2))
                disabling=pool.submit(m.set_enabled,self.actor,False)
                self.assertTrue(control_entered.wait(2))
                with self.assertRaises(TimeoutError):disabling.result(timeout=.1)
            finally:release.set()
            self.assertEqual(learning.result(timeout=3),1)
            self.assertFalse(disabling.result(timeout=3)['enabled'])
        self.assertEqual(m.learn(self.actor,str(uuid4()),'review',payload,None,after),0)
        self.assertIsNone(m.asr_context(self.actor.workspace_id,self.actor.doctor_id))
        # Disabling retains existing memory; forgetting is an explicit separate operation.
        self.assertEqual(len(m.view(self.actor)['terms']),1)
        self.assertEqual(m.forget(self.actor,{'all':True})['terms'],[])

    def test_memory_queued_learning_checks_preference_after_acquiring_lock(self):
        from threading import Event
        m=self.memory();waiting=Event();lock=m._lock
        after={'facts':[{'fact_id':'f','field_key':'diagnosis.name','value':{'kind':'text','text':'合成术语'}}]}
        def observed_lock(*args,**kwargs):
            waiting.set();return lock(*args,**kwargs)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.engine.begin() as c:
                lock(c,self.actor)
                c.execute(m.prefs.insert().values(workspace_id=self.actor.workspace_id,doctor_id=self.actor.doctor_id,enabled=False))
                with patch.object(m,'_lock',side_effect=observed_lock):
                    queued=pool.submit(m.learn,self.actor,str(uuid4()),'review',{'fact_ids':['f']},None,after)
                    self.assertTrue(waiting.wait(2))
            self.assertEqual(queued.result(timeout=3),0)
        self.assertEqual(m.view(self.actor)['terms'],[])

for _name,_value in list(vars(_MemoryControlConcurrencyTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemorySchemaTests:
    def test_memory_schema_requires_explicit_legacy_migration_and_preserves_data(self):
        m=self.memory()
        m.set_enabled(self.actor,False)
        m.add_phrase(self.actor,{'text':'合成常用语'})
        with self.engine.begin() as c:
            m.versions.drop(c)
            c.execute(text(f'ALTER TABLE "{m.schema}".prefs DROP COLUMN context_epoch'))
        with self.assertRaisesRegex(ValueError,'memory_migration_required'):m.initialize()
        m.migrate_legacy();m.migrate_legacy();m.initialize()
        self.assertFalse(m.enabled(self.actor))
        self.assertEqual(m.list_phrases(self.actor)['phrases'][0]['text'],'合成常用语')
        with self.engine.connect() as c:self.assertEqual(c.execute(select(m.versions.c.version)).scalars().all(),[2])

    def test_memory_schema_rejects_unknown_version_and_incomplete_legacy(self):
        m=self.memory()
        with self.engine.begin() as c:c.execute(update(m.versions).values(version=99))
        for operation in (m.initialize,m.migrate_legacy):
            with self.assertRaisesRegex(ValueError,'unsupported_memory_schema_version'):operation()
        with self.engine.begin() as c:
            m.versions.drop(c);m.phrases.drop(c)
        with self.assertRaisesRegex(ValueError,'incompatible_memory_schema'):m.migrate_legacy()
        from sqlalchemy import inspect
        with self.engine.connect() as c:self.assertNotIn('schema_versions',inspect(c).get_table_names(schema=m.schema))

    def test_memory_schema_rejects_column_drift_without_repair(self):
        m=self.memory()
        with self.engine.begin() as c:
            m.versions.drop(c)
            c.execute(text(f'ALTER TABLE "{m.schema}".phrases ALTER COLUMN text TYPE varchar(199)'))
        with self.assertRaisesRegex(ValueError,'incompatible_memory_schema'):m.migrate_legacy()
        from sqlalchemy import inspect
        with self.engine.connect() as c:self.assertNotIn('schema_versions',inspect(c).get_table_names(schema=m.schema))

for _name,_value in list(vars(_MemorySchemaTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryDispatchTests:
    def test_memory_revocation_blocks_unknown_retry_without_spending_budget(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        tasks.memory.set_enabled(self.actor,False)
        self.repo.resolve_asr(self.actor,ident,request)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)
        status=self.repo.asr_status(self.actor,ident)[0]
        self.assertEqual(status['state'],'failed');self.assertEqual(status['attempts'],1)
        self.assertEqual(status['error_code'],'asr_context_revoked')
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertIsNone(row['context'])
            self.assertCountEqual(c.execute(select(self.repo.t['asr_attempts'].c.outcome)).scalars().all(),['unknown','not_dispatched'])
        self.assertIsNone(tasks.claim('p'))

    def test_memory_delete_and_reenable_do_not_reauthorize_frozen_context(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        tasks.memory.forget(self.actor,{'all':True});tasks.memory.set_enabled(self.actor,True)
        self.repo.resolve_asr(self.actor,ident,request)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],1)

    def test_memory_context_expiry_blocks_retry_even_without_cleanup(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        tasks.memory.clock=lambda:datetime.now(timezone.utc)+timedelta(days=181)
        self.repo.resolve_asr(self.actor,ident,request)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],1)

    def test_memory_disabled_before_first_dispatch_uses_no_context(self):
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory()
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','合成术语')
        claim=tasks.claim('p');tasks.memory.set_enabled(self.actor,False)
        self.assertIsNone(tasks.dispatch(claim,'不得采用的预读取上下文'))
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],1)

    def test_memory_saved_result_survives_revocation_without_regeneration(self):
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory()
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','合成术语')
        claim=tasks.claim('p');tasks.dispatch(claim,None);tasks.save_result(claim,self.asr_payload(claim))
        tasks.memory.set_enabled(self.actor,False);tasks.release_result(claim)
        recovered=tasks.claim('p');self.assertEqual(recovered['state'],'result_ready')
        tasks.handoff(recovered,'asr-test')
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],1)
        self.assertEqual(self.count('jobs'),1)

    def test_memory_removed_adapter_cannot_reuse_old_context(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        tasks.memory=None
        self.repo.resolve_asr(self.actor,ident,request)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)

    def test_context_v5_migration_blocks_unversioned_context_and_preserves_audio(self):
        from unicare_scribe.adapters.persistence.schema import upgrade_context_schema
        tasks,ident,rid=self.asr_fixture();t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:
            c.execute(update(t).where(t.c.recording_id==rid).values(context='旧上下文',context_frozen=True))
            c.execute(text(f'ALTER TABLE "{self.schema}".asr_tasks DROP COLUMN context_authorization'))
            c.execute(update(self.repo.t['schema_versions']).values(version=5))
        upgrade_context_schema(self.engine,self.schema);upgrade_context_schema(self.engine,self.schema)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)
        self.assertEqual(self.count('capture_audio'),1)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],0)

    def test_memory_v1_epoch_migration_preserves_disabled_preference(self):
        m=self.memory();m.set_enabled(self.actor,False)
        with self.engine.begin() as c:
            c.execute(text(f'ALTER TABLE "{m.schema}".prefs DROP COLUMN context_epoch'))
            c.execute(update(m.versions).values(version=1))
        m.migrate_legacy();m.initialize()
        self.assertFalse(m.enabled(self.actor))
        with self.engine.connect() as c:self.assertEqual(c.execute(select(m.prefs.c.context_epoch)).scalar_one(),0)

for _name,_value in list(vars(_MemoryDispatchTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryDispatchWorkflowTests:
    def test_memory_block_then_explicit_context_free_retry_calls_provider_once(self):
        from unicare_scribe.application.transcription import TranscriptionWorker
        tasks,ident,rid,old,request=self.unknown_asr()
        tasks.memory.forget(self.actor,{'all':True})
        self.repo.resolve_asr(self.actor,ident,request)
        class ASR:
            fingerprint='p'
            calls=[]
            def transcribe(self,content,**kwargs):
                self.calls.append(kwargs);return '合成原文。'
        provider=ASR();worker=TranscriptionWorker(tasks,provider,service_id='asr-test',memory=tasks.memory)
        self.assertEqual(worker.run_once(),'context_blocked');self.assertEqual(provider.calls,[])
        retry={**request,'request_id':str(uuid4()),'expected_state':'failed','without_memory':True}
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):
            self.repo.resolve_asr(self.actor,ident,{**retry,'without_memory':False})
        receipt=self.repo.resolve_asr(self.actor,ident,retry)
        # Even new learned terms cannot enter an explicitly context-free retry.
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','新词条')
        self.assertEqual(worker.run_once(),'completed')
        self.assertEqual(provider.calls,[{'mime':'audio/wav'}])
        self.assertEqual(self.repo.resolve_asr(self.actor,ident,retry),receipt)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],2)
        self.assertEqual(self.count('jobs'),1)

for _name,_value in list(vars(_MemoryDispatchWorkflowTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryDispatchDeadlineTests:
    def test_memory_authorization_wait_cannot_extend_asr_lease(self):
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory();claim=tasks.claim('p')
        t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(lease_until=func.clock_timestamp()+text("interval '150 milliseconds'")))
        original=tasks.memory.context_snapshot
        def delayed(c,actor):
            c.execute(text('SELECT pg_sleep(0.2)'))
            return original(c,actor)
        with patch.object(tasks.memory,'context_snapshot',side_effect=delayed):
            with self.assertRaisesRegex(ApplicationError,'asr_lease_lost'):tasks.dispatch(claim,None)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],0)

for _name,_value in list(vars(_MemoryDispatchDeadlineTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryContextCleanupTests:
    def test_context_cleanup_keeps_revocation_fence_audio_and_unknown_history(self):
        tasks,ident,rid,old,request=self.unknown_asr();tasks.memory.set_enabled(self.actor,False)
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),1)
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),0)
        self.assertEqual(self.count('capture_audio'),1)
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertIsNone(row['context']);self.assertEqual(row['context_authorization'],{'origin':'revoked'})
            self.assertEqual(row['state'],'unknown');self.assertEqual(row['attempts'],1)
        self.repo.resolve_asr(self.actor,ident,request)
        claim=tasks.claim('p')
        with self.assertRaisesRegex(ApplicationError,'asr_context_revoked'):tasks.dispatch(claim,None)
        self.assertEqual(self.repo.asr_status(self.actor,ident)[0]['attempts'],1)

    def test_context_cleanup_preserves_saved_result_and_delivery(self):
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory()
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','合成术语')
        claim=tasks.claim('p');tasks.dispatch(claim,None);payload=self.asr_payload(claim);tasks.save_result(claim,payload)
        tasks.memory.forget(self.actor,{'all':True})
        self.assertEqual(tasks.purge_revoked_contexts(),1)
        with self.engine.connect() as c:
            row=c.execute(select(self.repo.t['asr_tasks'])).mappings().one()
            self.assertEqual(row['result'],payload);self.assertEqual(row['lease_token'],claim['lease_token'])
        self.assertEqual(tasks.handoff(claim,'asr-test')['status'],'persisted')
        self.assertEqual(self.count('jobs'),1)

    def test_context_cleanup_filters_valid_rows_before_limit_and_is_bounded(self):
        from unicare_scribe.ports.transcription import TranscriptionError
        memory=self.memory();recordings=[]
        for _ in range(3):
            tasks,ident,rid=self.asr_fixture();tasks.memory=memory
            with self.engine.begin() as c:memory._bump(c,self.actor,ident,'term','合成术语')
            claim=tasks.claim('p');tasks.dispatch(claim,None)
            tasks.fail(claim,TranscriptionError('asr_timeout'),max_attempts=3);recordings.append(rid)
        t=self.repo.t['asr_tasks'];last=max(recordings)
        with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==last).values(context_authorization=None))
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),1)
        with self.engine.connect() as c:
            self.assertIsNone(c.execute(select(t.c.context).where(t.c.recording_id==last)).scalar_one())
            self.assertEqual(c.execute(select(func.count()).select_from(t).where(t.c.context.is_not(None))).scalar_one(),2)
        memory.set_enabled(self.actor,False)
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),1)
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),1)
        self.assertEqual(tasks.purge_revoked_contexts(batch_size=1),0)
        for size in (0,1001,True):
            with self.assertRaises(ApplicationError):tasks.purge_revoked_contexts(batch_size=size)

for _name,_value in list(vars(_MemoryContextCleanupTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MemoryRunningCleanupTests:
    def test_context_cleanup_during_dispatched_call_preserves_result_authority(self):
        tasks,ident,rid=self.asr_fixture();tasks.memory=self.memory()
        with self.engine.begin() as c:tasks.memory._bump(c,self.actor,ident,'term','合成术语')
        claim=tasks.claim('p');tasks.dispatch(claim,None)
        # Simulate a frozen context reaching its retention deadline while audio stays live.
        t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:
            auth=c.execute(select(t.c.context_authorization)).scalar_one()
            auth['expires_at']=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
            c.execute(update(t).where(t.c.recording_id==rid).values(context_authorization=auth))
        self.assertEqual(tasks.purge_revoked_contexts(),1)
        status=self.repo.asr_status(self.actor,ident)[0]
        self.assertEqual(status['state'],'running');self.assertEqual(status['attempts'],1)
        tasks.save_result(claim,self.asr_payload(claim));tasks.handoff(claim,'asr-test')
        self.assertEqual(self.count('jobs'),1)

for _name,_value in list(vars(_MemoryRunningCleanupTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _ContextCleanupStatusTests:
    def test_context_status_distinguishes_locked_batch_from_empty_backlog(self):
        tasks,ident,rid,old,request=self.unknown_asr()
        self.assertEqual(tasks.context_cleanup_status()['pending_contexts'],0)
        tasks.memory.set_enabled(self.actor,False)
        d=self.repo.t['drafts']
        with self.engine.begin() as c:
            c.execute(select(d).where(d.c.id==ident).with_for_update())
            self.assertEqual(tasks.purge_revoked_contexts(),0)
            status=tasks.context_cleanup_status()
            self.assertEqual(status,dict(pending_contexts=1,unverified_contexts=0,revoked_contexts=1,
                expired_contexts=0,oldest_expired_seconds=None))
        self.assertEqual(tasks.purge_revoked_contexts(),1)
        self.assertEqual(tasks.context_cleanup_status()['pending_contexts'],0)

    def test_context_status_counts_expiry_without_clearing_sensitive_content(self):
        tasks,ident,rid,old,request=self.unknown_asr();t=self.repo.t['asr_tasks']
        with self.engine.begin() as c:
            auth=c.execute(select(t.c.context_authorization)).scalar_one()
            auth['expires_at']=(datetime.now(timezone.utc)-timedelta(seconds=60)).isoformat()
            c.execute(update(t).where(t.c.recording_id==rid).values(context_authorization=auth))
        status=tasks.context_cleanup_status()
        self.assertEqual(status['pending_contexts'],1);self.assertEqual(status['expired_contexts'],1)
        self.assertGreaterEqual(status['oldest_expired_seconds'],60)
        self.assertNotIn(rid,json.dumps(status));self.assertNotIn('原始上下文',json.dumps(status,ensure_ascii=False))
        with self.engine.connect() as c:self.assertIsNotNone(c.execute(select(t.c.context)).scalar_one())
        with self.engine.begin() as c:c.execute(update(t).where(t.c.recording_id==rid).values(context_authorization=None))
        self.assertEqual(tasks.context_cleanup_status()['unverified_contexts'],1)

for _name,_value in list(vars(_ContextCleanupStatusTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _SemanticConfirmationTests:
    def test_semantic_only_edits_replace_review_evidence_and_revoke_old_output(self):
        from unicare_scribe.domain.review_events import reviewed_fact_ids
        from unicare_scribe.qc.f1 import run_qc
        for attribute in ('polarity','certainty','temporal_context'):
            with self.subTest(attribute=attribute):
                ident,current,old_output,old_request=self.prepared()
                confirmed=self.service.confirm(self.actor,ident,old_request)
                edit=self.edit_request(current);fact=current['snapshot']['facts'][0]
                replacement=edit['edits'][0]['replacement']
                replacement['value']=copy.deepcopy(fact['value'])
                alternatives={'polarity':('affirmed','denied'),'certainty':('stated','suspected'),
                              'temporal_context':('current','historical')}
                replacement[attribute]=next(value for value in alternatives[attribute] if value!=fact[attribute])
                edit['expected_confirmation_id']=confirmed['confirmation_id']
                changed=self.service.change(self.actor,ident,'edit',edit);snapshot=changed['snapshot']
                updated=next(f for f in snapshot['facts'] if f['fact_id']==fact['fact_id'])
                self.assertEqual(updated['value'],fact['value'])
                self.assertEqual(updated[attribute],replacement[attribute])
                self.assertEqual(updated['review_status'],'reviewed')
                self.assertIsNone(changed['confirmation_id'])
                event=next(e for e in snapshot['review_events'] if e['event_id']==edit['request_id'])
                self.assertEqual(event['kind'],'edit_facts');self.assertEqual(event['actor_id'],self.actor.doctor_id)
                self.assertIn(fact['fact_id'],reviewed_fact_ids(snapshot))
                # Old events alone cannot authorize the changed semantics, even with reviewed=true.
                forged=copy.deepcopy(snapshot)
                forged['review_events']=[e for e in forged['review_events'] if e['event_id']!=edit['request_id']]
                self.assertNotIn(fact['fact_id'],reviewed_fact_ids(forged))
                self.assertTrue(any(f.get('code')=='facts_unreviewed' for f in run_qc(forged,policy=self.policy)['findings']))
                with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):
                    self.service.confirm(self.actor,ident,old_request)
                reused={**old_request,'request_id':str(uuid4()),'revision':snapshot['revision'],
                        'body_hash':snapshot['body_hash'],'qc_run_id':changed['qc']['qc_run_id']}
                with self.assertRaisesRegex(ApplicationError,'output_expired'):
                    self.service.confirm(self.actor,ident,reused)
                prepared=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=snapshot['revision'],
                    device_id=self.device,field_keys=old_output['field_keys']))
                fresh={**reused,'request_id':str(uuid4()),'prepared_output_id':prepared['prepared_output_id']}
                result=self.service.confirm(self.actor,ident,fresh)
                self.assertEqual(result['revision'],snapshot['revision'])
                self.assertNotEqual(result['confirmation_id'],confirmed['confirmation_id'])

for _name,_value in list(vars(_SemanticConfirmationTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MedicationRelationConfirmationTests:
    def test_swapped_medication_doses_repaired_without_cross_group_edits_or_old_confirmation(self):
        from unicare_scribe.domain.review_events import reviewed_fact_ids
        draft,_=self.create();ident=draft['draft_id']
        original=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        sources=copy.deepcopy(original['sources'])
        for source in sources:source['expires_at']=draft['expires_at']
        source=sources[0]
        source['segments'].extend([{'segment_id':'med-a','text':'药甲1片'},{'segment_id':'med-b','text':'药乙2片'}])
        candidates=[]
        for n,fact in enumerate(original['facts']):
            candidate={k:copy.deepcopy(fact[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            for ref in candidate['evidence']:ref['draft_id']=ident
            candidates.append(dict(candidate,candidate_id=str(n),candidate_item_key='diagnosis' if fact['item_id'] else None))
        for field,value,group,segment,start,end in [
            ('name','药甲','a','med-a',0,2),('dose','2片','a','med-b',2,4),
            ('name','药乙','b','med-b',0,2),('dose','1片','b','med-a',2,4)]:
            candidates.append(dict(candidate_id='med-'+group+field,field_key='plan.medications.'+field,
                candidate_item_key=group,value={'kind':'text','text':value},polarity='affirmed',certainty='stated',temporal_context='planned',
                evidence=[dict(draft_id=ident,source_id=source['source_id'],source_revision=source['source_revision'],segment_id=segment,start=start,end=end)]))
        result=process_initial(ident,1,'test@1','first',draft['expires_at'],sources,dict(base_revision=1,candidates=candidates),policy=self.policy)
        self.repo.publish_initial(self.actor,ident,result)
        # Deliberately simulate a mistaken human review: the test checks recovery, not automatic semantic detection.
        current=self.service.change(self.actor,ident,'review',dict(request_id=str(uuid4()),base_revision=2,
            fact_ids=[f['fact_id'] for f in result['snapshot']['facts']]))
        names={f['value']['text']:f['item_id'] for f in current['snapshot']['facts'] if f['field_key']=='plan.medications.name'}
        fields=['chief_complaint','diagnosis.name','plan.medications.name','plan.medications.dose','plan.advice']
        out=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=current['snapshot']['revision'],device_id=self.device,field_keys=fields))
        old_request=dict(request_id=str(uuid4()),revision=current['snapshot']['revision'],body_hash=current['snapshot']['body_hash'],
            prepared_output_id=out['prepared_output_id'],qc_run_id=current['qc']['qc_run_id'],resolutions=[])
        confirmation=self.service.confirm(self.actor,ident,old_request)
        dose=next(f for f in current['snapshot']['facts'] if f['item_id']==names['药甲'] and f['field_key']=='plan.medications.dose')
        # Generic edit cannot relocate a dosage fact into the other medication object.
        replacement={k:copy.deepcopy(dose[k]) for k in ('field_key','value','polarity','certainty','temporal_context','item_id')}
        replacement['item_id']=names['药乙']
        bad=dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],expected_confirmation_id=confirmation['confirmation_id'],
            edits=[dict(op='replace',fact_id=dose['fact_id'],item_id=dose['item_id'],replacement=replacement)])
        from unicare_scribe.domain.facts import FactError
        with self.assertRaisesRegex(FactError,'edit_identity_mismatch'):self.service.change(self.actor,ident,'edit',bad)
        self.assertEqual(self.repo.read(self.actor,ident)['confirmation_id'],confirmation['confirmation_id'])
        for name,correct in [('药甲','1片'),('药乙','2片')]:
            previous=copy.deepcopy(current['snapshot']);request=self.medication_request(current,names[name])
            if name=='药甲':request['expected_confirmation_id']=confirmation['confirmation_id']
            for field in request['fields']:
                if field['field_key']=='plan.medications.dose':field['value']['text']=correct
            current=self.service.change(self.actor,ident,'edit-medication',request)
            self.assertIsNone(current['confirmation_id'])
            snapshot=current['snapshot'];group=[f for f in snapshot['facts'] if f['item_id']==names[name]]
            newdose=next(f for f in group if f['field_key']=='plan.medications.dose')
            olddose=next(f for f in previous['facts'] if f['fact_id']==newdose['fact_id'])
            self.assertEqual(newdose['value']['text'],correct)
            self.assertEqual(newdose['source'],'doctor_edited')
            self.assertEqual(newdose['evidence'],olddose['evidence']) # provenance, not proof of corrected value
            self.assertIn(newdose['fact_id'],reviewed_fact_ids(snapshot))
            without_new=copy.deepcopy(snapshot)
            without_new['review_events']=[e for e in without_new['review_events'] if e['event_id']!=request['request_id']]
            self.assertNotIn(newdose['fact_id'],reviewed_fact_ids(without_new))
            self.assertEqual([f for f in snapshot['facts'] if f['item_id']!=names[name]],
                [f for f in previous['facts'] if f['item_id']!=names[name]])
            with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,ident,old_request)
        snapshot=current['snapshot']
        stale={**old_request,'request_id':str(uuid4()),'revision':snapshot['revision'],'body_hash':snapshot['body_hash'],'qc_run_id':current['qc']['qc_run_id']}
        with self.assertRaisesRegex(ApplicationError,'output_expired'):self.service.confirm(self.actor,ident,stale)
        fresh=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=snapshot['revision'],device_id=self.device,field_keys=fields))
        confirmed=self.service.confirm(self.actor,ident,{**stale,'request_id':str(uuid4()),'prepared_output_id':fresh['prepared_output_id']})
        self.assertEqual(confirmed['revision'],snapshot['revision'])
        self.assertNotEqual(confirmed['confirmation_id'],confirmation['confirmation_id'])

for _name,_value in list(vars(_MedicationRelationConfirmationTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _ReviseSourceTransactionTests:
    def test_revise_source_atomic_idempotent_scoped_and_confirmable(self):
        from unicare_scribe.domain.append import append_source
        from unicare_scribe.contracts import ContractError
        ident,current,old_output,old_request=self.prepared()
        old_confirm=self.service.confirm(self.actor,ident,old_request)
        source=copy.deepcopy(current['snapshot']['sources'][0]);source['source_id']=str(uuid4())
        source['segments']=[{'segment_id':'fix','text':'更正为五天'}]
        appended=append_source(current['snapshot'],source,{'base_revision':current['snapshot']['revision'],'candidates':[]},policy=self.policy)
        with self.repo.transaction(self.actor,ident) as tx:tx.write_revision(appended['snapshot'],appended['qc'])
        current=self.repo.read(self.actor,ident);s=current['snapshot'];fact=s['facts'][0]
        evidence=next(c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'])
        request=dict(request_id=str(uuid4()),base_revision=s['revision'],fact_id=fact['fact_id'],evidence=evidence,
            value={'kind':'text','text':'咳嗽五天'},polarity='affirmed',certainty='stated',temporal_context='current')
        for actor in (self.other,self.foreign):
            with self.assertRaises(ApplicationError):self.service.change(actor,ident,'revise-source',request)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,ident,'revise-source',request)
        self.assertEqual(self.repo.read(self.actor,ident),current)
        results=self.race(*[lambda:self.service.change(self.actor,ident,'revise-source',request) for _ in range(2)])
        self.assertEqual([x[0] for x in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        changed=results[0][1];snapshot=changed['snapshot']
        self.assertEqual(snapshot['revision'],s['revision']+1)
        self.assertEqual(snapshot['review_events'][-1]['actor_id'],self.actor.doctor_id)
        self.assertEqual(snapshot['source_coverage'][-1]['status'],'doctor_revised')
        with self.assertRaisesRegex(ApplicationError,'source_span_changed'):
            self.service.change(self.actor,ident,'revise-source',{**request,'request_id':str(uuid4()),'base_revision':snapshot['revision']})
        with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,ident,old_request)
        prepared=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=snapshot['revision'],device_id=self.device,field_keys=old_output['field_keys']))
        confirmation=self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=snapshot['revision'],body_hash=snapshot['body_hash'],
            qc_run_id=changed['qc']['qc_run_id'],prepared_output_id=prepared['prepared_output_id'],resolutions=[]))
        self.assertNotEqual(confirmation['confirmation_id'],old_confirm['confirmation_id'])
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        token='revise_source_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        with TestClient(create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver')) as client:
            url=f'/api/drafts/{ident}/revise-source';headers={'Authorization':'Bearer '+token}
            self.assertEqual(client.post(url,json=request).status_code,401)
            response=client.post(url,json=request,headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['snapshot']['revision'],snapshot['revision'])
            self.assertEqual(client.post(url,json={**request,'actor_id':self.actor.doctor_id},headers=headers).status_code,422)

for _name,_value in list(vars(_ReviseSourceTransactionTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _UndoSourceRevisionTests:
    def source_revision_fixture(self):
        from unicare_scribe.domain.append import append_source
        ident,current=self.ready()
        source=copy.deepcopy(current['snapshot']['sources'][0]);source['source_id']=str(uuid4())
        source['segments']=[{'segment_id':'correction','text':'更正为五天'}]
        appended=append_source(current['snapshot'],source,{'base_revision':current['snapshot']['revision'],'candidates':[]},policy=self.policy)
        with self.repo.transaction(self.actor,ident) as tx:tx.write_revision(appended['snapshot'],appended['qc'])
        before=self.repo.read(self.actor,ident);s=before['snapshot'];fact=s['facts'][0]
        evidence=next(c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'])
        revise=dict(request_id=str(uuid4()),base_revision=s['revision'],fact_id=fact['fact_id'],evidence=evidence,
            value={'kind':'text','text':'咳嗽五天'},polarity='affirmed',certainty='stated',temporal_context='current')
        revised=self.service.change(self.actor,ident,'revise-source',revise)
        undo=dict(request_id=str(uuid4()),base_revision=revised['snapshot']['revision'],revise_request_id=revise['request_id'])
        return ident,before,revised,revise,undo

    def test_source_revision_undo_scoped_atomic_preserves_other_work_and_http_replay(self):
        ident,before,revised,revise,undo=_UndoSourceRevisionTests.source_revision_fixture(self)
        old=before['snapshot']['facts'][0]
        preview=self.repo.read(self.actor,ident)['source_revision_undos'][0]
        self.assertEqual(preview['before_fact'],old);self.assertEqual(preview['revise_request_id'],revise['request_id'])
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.undo_source_revision(actor,ident,undo)
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.repo.read(actor,ident)
        read_only=ActorContext(self.actor.workspace_id,self.actor.doctor_id,frozenset({'draft:read'}))
        with self.assertRaisesRegex(ApplicationError,'forbidden'):self.service.undo_source_revision(read_only,ident,undo)
        other=next(f for f in revised['snapshot']['facts'] if f['fact_id']!=old['fact_id'])
        replacement={k:copy.deepcopy(other[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement['value']={'kind':'text','text':'其他事实的新内容'}
        changed=self.service.change(self.actor,ident,'edit',dict(request_id=str(uuid4()),base_revision=undo['base_revision'],
            edits=[dict(op='replace',fact_id=other['fact_id'],item_id=other['item_id'],replacement=replacement)]))
        undo['base_revision']=changed['snapshot']['revision'];latest=self.repo.read(self.actor,ident)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.undo_source_revision(self.actor,ident,undo)
        self.assertEqual(self.repo.read(self.actor,ident),latest)
        restored=self.service.undo_source_revision(self.actor,ident,undo)
        self.assertEqual(self.service.undo_source_revision(self.actor,ident,undo),restored)
        self.assertEqual([f for f in restored['snapshot']['facts'] if f['fact_id']!=old['fact_id']],
                         [f for f in changed['snapshot']['facts'] if f['fact_id']!=old['fact_id']])
        self.assertEqual(restored['snapshot']['review_events'][-1]['actor_id'],self.actor.doctor_id)
        self.assertEqual(restored['snapshot']['source_coverage'][-1]['status'],'unassigned')
        self.assertNotIn('source_revision_undos',self.repo.read(self.actor,ident))
        another={**undo,'request_id':str(uuid4()),'base_revision':restored['snapshot']['revision']}
        with self.assertRaisesRegex(ApplicationError,'source_revision_already_undone'):self.service.undo_source_revision(self.actor,ident,another)
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        token='undo_source_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        with TestClient(create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver')) as client:
            url=f'/api/drafts/{ident}/undo-source-revision';headers={'Authorization':'Bearer '+token}
            self.assertEqual(client.post(url,json=undo).status_code,401)
            response=client.post(url,json=undo,headers=headers);self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['snapshot'],restored['snapshot'])
            for key,value in [('actor_id',self.actor.doctor_id),('before_fact',old),('fact_id',old['fact_id'])]:
                self.assertEqual(client.post(url,json={**undo,key:value},headers=headers).status_code,422)
            unknown={**another,'revise_request_id':str(uuid4())}
            self.assertEqual(client.post(url,json=unknown,headers=headers).status_code,409)

    def test_source_revision_undo_concurrent_retry_applies_once(self):
        ident,_,revised,revise,undo=_UndoSourceRevisionTests.source_revision_fixture(self)
        results=self.race(*[lambda:self.service.undo_source_revision(self.actor,ident,undo) for _ in range(2)])
        self.assertEqual([x[0] for x in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        current=self.repo.read(self.actor,ident)['snapshot']
        self.assertEqual(current['revision'],revised['snapshot']['revision']+1)
        self.assertEqual(len([e for e in current['review_events'] if e['kind']=='undo_source_revision']),1)
        table=self.repo.t['audit_outbox']
        with self.engine.connect() as c:
            count=c.execute(select(func.count()).select_from(table).where(table.c.draft_id==ident,table.c.kind=='source_revision_undone')).scalar_one()
        self.assertEqual(count,1)

    def test_source_revision_undo_rejects_target_change_and_deleted_target(self):
        for remove in (False,True):
            ident,_,revised,revise,undo=_UndoSourceRevisionTests.source_revision_fixture(self)
            target=next(f for f in revised['snapshot']['facts'] if f['fact_id']==revise['fact_id'])
            edit=dict(op='remove' if remove else 'replace',fact_id=target['fact_id'],item_id=target['item_id'])
            if not remove:
                edit['replacement']={k:copy.deepcopy(target[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
                edit['replacement']['certainty']='suspected'
            changed=self.service.change(self.actor,ident,'edit',dict(request_id=str(uuid4()),base_revision=undo['base_revision'],edits=[edit]))
            undo['base_revision']=changed['snapshot']['revision']
            with self.assertRaisesRegex(ApplicationError,'source_revision_dependency_changed'):self.service.undo_source_revision(self.actor,ident,undo)
            self.assertNotIn('source_revision_undos',self.repo.read(self.actor,ident))
            self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],changed['snapshot'])

    def test_source_revision_undo_revokes_confirmation_and_requires_source_resolution_again(self):
        ident,_,revised,revise,undo=_UndoSourceRevisionTests.source_revision_fixture(self)
        s=revised['snapshot'];fields=['chief_complaint','diagnosis.name','plan.advice']
        output=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=fields))
        confirm_request=dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],qc_run_id=revised['qc']['qc_run_id'],
            prepared_output_id=output['prepared_output_id'],resolutions=[])
        confirmed=self.service.confirm(self.actor,ident,confirm_request)
        with self.assertRaisesRegex(ApplicationError,'confirmation_changed'):self.service.undo_source_revision(self.actor,ident,undo)
        undo['expected_confirmation_id']=confirmed['confirmation_id']
        with self.engine.begin() as c:
            d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==ident).values(active_input=True))
        with self.assertRaisesRegex(ApplicationError,'input_active'):self.service.undo_source_revision(self.actor,ident,undo)
        with self.engine.begin() as c:c.execute(update(d).where(d.c.id==ident).values(active_input=False))
        restored=self.service.undo_source_revision(self.actor,ident,undo)
        self.assertIsNone(restored['confirmation_id'])
        with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,ident,confirm_request)
        restored_snapshot=restored['snapshot']
        preview=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=restored_snapshot['revision'],device_id=self.device,field_keys=fields))
        with self.assertRaisesRegex(ApplicationError,'qc_not_passed'):
            self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=restored_snapshot['revision'],body_hash=restored_snapshot['body_hash'],
                qc_run_id=restored['qc']['qc_run_id'],prepared_output_id=preview['prepared_output_id'],resolutions=[]))
        new_revise={**revise,'request_id':str(uuid4()),'base_revision':restored['snapshot']['revision']}
        latest=self.service.change(self.actor,ident,'revise-source',new_revise);s=latest['snapshot']
        output=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=fields))
        fresh=self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],
            qc_run_id=latest['qc']['qc_run_id'],prepared_output_id=output['prepared_output_id'],resolutions=[]))
        self.assertNotEqual(fresh['confirmation_id'],confirmed['confirmation_id'])
        replay=self.service.undo_source_revision(self.actor,ident,undo)
        self.assertEqual(replay['snapshot'],restored['snapshot'])
        current=self.repo.read(self.actor,ident)
        self.assertEqual(current['snapshot'],latest['snapshot']);self.assertEqual(current['confirmation_id'],fresh['confirmation_id'])

    def test_source_revision_undo_expiry_and_deletion_refuse_history_even_on_replay(self):
        for expire in (True,False):
            ident,_,_,_,undo=_UndoSourceRevisionTests.source_revision_fixture(self)
            self.service.undo_source_revision(self.actor,ident,undo)
            if expire:
                with self.engine.begin() as c:
                    d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==ident).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
            else:self.repo.delete_draft(self.actor,ident)
            with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.service.undo_source_revision(self.actor,ident,undo)
            with self.assertRaisesRegex(ApplicationError,'draft_expired'):self.repo.read(self.actor,ident)

for _name,_value in list(vars(_UndoSourceRevisionTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _MultiSourceRevisionTests:
    def multi_source_fixture(self):
        from unicare_scribe.domain.append import append_source
        ident,current=self.ready()
        field=dict(field_key='past_history',item_id=None,value=dict(kind='text',text='既往甲病'),
                   polarity='affirmed',certainty='stated',temporal_context='historical')
        current=self.service.change(self.actor,ident,'add',dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],facts=[field]))
        source=copy.deepcopy(current['snapshot']['sources'][0]);source['source_id']=str(uuid4())
        source['segments']=[dict(segment_id='b',text='既往乙病'),dict(segment_id='middle',text='检查正常'),dict(segment_id='c',text='既往丙病')]
        ref=dict(draft_id=ident,source_id=source['source_id'],source_revision=source['source_revision'],segment_id='middle',start=0,end=4)
        candidate=dict(candidate_id='middle',candidate_item_key=None,field_key='auxiliary',value=dict(kind='text',text='检查正常'),
                       polarity='affirmed',certainty='stated',temporal_context='current',evidence=[ref])
        appended=append_source(current['snapshot'],source,dict(base_revision=current['snapshot']['revision'],candidates=[candidate]),policy=self.policy)
        with self.repo.transaction(self.actor,ident) as tx:tx.write_revision(appended['snapshot'],appended['qc'])
        neighbor=next(f for f in appended['snapshot']['facts'] if f['field_key']=='auxiliary')
        before=self.service.change(self.actor,ident,'review',dict(request_id=str(uuid4()),base_revision=appended['snapshot']['revision'],fact_ids=[neighbor['fact_id']]))
        s=before['snapshot'];neighbor=next(f for f in s['facts'] if f['field_key']=='auxiliary')
        target=next(f for f in s['facts'] if f['field_key']=='past_history')
        refs=[c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'] and c['status']=='unassigned']
        self.assertEqual(len(refs),2)
        request=dict(request_id=str(uuid4()),base_revision=s['revision'],fact_id=target['fact_id'],evidences=refs,
            value=dict(kind='text',text='既往甲病；既往乙病；既往丙病'),polarity='affirmed',certainty='stated',temporal_context='historical')
        return ident,before,request,neighbor

    def test_multi_source_revision_atomic_rollback_concurrent_http_and_conflict(self):
        ident,before,request,neighbor=_MultiSourceRevisionTests.multi_source_fixture(self)
        consumed=neighbor['evidence'][0]
        bad={**request,'evidences':[request['evidences'][0],consumed]}
        with self.assertRaisesRegex(ApplicationError,'source_span_changed'):self.service.change(self.actor,ident,'revise-source',bad)
        self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],before['snapshot'])
        for actor in (self.other,self.foreign):
            with self.assertRaisesRegex(ApplicationError,'not_found'):self.service.change(actor,ident,'revise-source',request)
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.change(self.actor,ident,'revise-source',request)
        self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],before['snapshot'])
        results=self.race(*[lambda:self.service.change(self.actor,ident,'revise-source',request) for _ in range(2)])
        self.assertEqual([x[0] for x in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        revised=results[0][1];s=revised['snapshot']
        self.assertEqual(s['revision'],before['snapshot']['revision']+1)
        event=s['review_events'][-1];self.assertEqual(event['evidences'],request['evidences'])
        self.assertEqual(event['actor_id'],self.actor.doctor_id)
        self.assertEqual([f for f in s['facts'] if f['fact_id']==neighbor['fact_id']],[neighbor])
        for ref in request['evidences']:
            self.assertEqual(next(c for c in s['source_coverage'] if c['evidence']==ref)['doctor_event_id'],request['request_id'])
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        token='multi_source_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        with TestClient(create_app(self.repo,auth,templates={'test':self.policy},allowed_origin='http://testserver')) as client:
            url=f'/api/drafts/{ident}/revise-source';headers={'Authorization':'Bearer '+token}
            self.assertEqual(client.post(url,json=request).status_code,401)
            response=client.post(url,json=request,headers=headers);self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['snapshot'],s)
            dual={**request,'evidence':request['evidences'][0]}
            self.assertEqual(client.post(url,json=dual,headers=headers).status_code,422)
            replay={**request,'request_id':str(uuid4()),'base_revision':s['revision']}
            response=client.post(url,json=replay,headers=headers)
            self.assertEqual(response.status_code,409,response.text);self.assertEqual(response.json()['error']['code'],'source_span_changed')
            # Source assignment uses the same explicit conflict response, so its UI can refresh too.
            assignment=dict(request_id=str(uuid4()),base_revision=s['revision'],evidence=request['evidences'][0],
                field_key='allergy',polarity='affirmed',certainty='stated',temporal_context='historical')
            response=client.post(f'/api/drafts/{ident}/assign-source',json=assignment,headers=headers)
            self.assertEqual(response.status_code,409,response.text);self.assertEqual(response.json()['error']['code'],'source_span_changed')

    def test_multi_source_revision_confirm_undo_all_spans_and_fresh_confirmation(self):
        ident,before,request,neighbor=_MultiSourceRevisionTests.multi_source_fixture(self)
        revised=self.service.change(self.actor,ident,'revise-source',request);s=revised['snapshot']
        fields=['chief_complaint','diagnosis.name','plan.advice','past_history']
        output=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=fields))
        self.assertIn(request['value']['text'],output['final_utf8'])
        confirm_request=dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],qc_run_id=revised['qc']['qc_run_id'],
            prepared_output_id=output['prepared_output_id'],resolutions=[])
        confirmed=self.service.confirm(self.actor,ident,confirm_request)
        options=self.repo.read(self.actor,ident)['source_revision_undos']
        self.assertEqual(len(options),1);self.assertEqual(options[0]['revise_request_id'],request['request_id'])
        undo=dict(request_id=str(uuid4()),base_revision=s['revision'],revise_request_id=request['request_id'],expected_confirmation_id=confirmed['confirmation_id'])
        with patch.object(DraftTransaction,'remember',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError):self.service.undo_source_revision(self.actor,ident,undo)
        self.assertEqual(self.repo.read(self.actor,ident)['confirmation_id'],confirmed['confirmation_id'])
        self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],s)
        results=self.race(*[lambda:self.service.undo_source_revision(self.actor,ident,undo) for _ in range(2)])
        self.assertEqual([x[0] for x in results],['ok','ok']);self.assertEqual(results[0][1],results[1][1])
        restored=results[0][1];r=restored['snapshot']
        self.assertEqual(r['revision'],s['revision']+1)
        for ref in request['evidences']:
            self.assertEqual(next(c for c in r['source_coverage'] if c['evidence']==ref)['status'],'unassigned')
        self.assertEqual(next(f for f in r['facts'] if f['fact_id']==neighbor['fact_id']),neighbor)
        self.assertEqual(next(f for f in r['facts'] if f['fact_id']==request['fact_id'])['value'],dict(kind='text',text='既往甲病'))
        with self.assertRaisesRegex(ApplicationError,'confirmation_revoked'):self.service.confirm(self.actor,ident,confirm_request)
        preview=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=r['revision'],device_id=self.device,field_keys=fields))
        with self.assertRaisesRegex(ApplicationError,'qc_not_passed'):
            self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=r['revision'],body_hash=r['body_hash'],qc_run_id=restored['qc']['qc_run_id'],
                prepared_output_id=preview['prepared_output_id'],resolutions=[]))
        latest=self.service.change(self.actor,ident,'revise-source',{**request,'request_id':str(uuid4()),'base_revision':r['revision']})
        s=latest['snapshot'];output=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=fields))
        fresh=self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],qc_run_id=latest['qc']['qc_run_id'],
            prepared_output_id=output['prepared_output_id'],resolutions=[]))
        self.assertNotEqual(fresh['confirmation_id'],confirmed['confirmation_id'])

for _name,_value in list(vars(_MultiSourceRevisionTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)

class _ExternalQCReturnTests:
    def qc_client(self,transport):
        from hashlib import sha256
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        from unicare_scribe.adapters.qc.meddocqc import ConnotationQC,MeddocqcClient
        from unicare_scribe.adapters.safety.medication import MedicationCheck
        token='external_qc_'+'x'*32
        auth=BearerAuth([dict(token_sha256=sha256(token.encode()).hexdigest(),role='doctor',workspace_id=self.actor.workspace_id,
            doctor_id=self.actor.doctor_id,scopes=sorted(self.actor.scopes),expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())])
        qc=ConnotationQC(MeddocqcClient('http://synthetic-provider','k',transport=transport))
        med=MedicationCheck('http://synthetic-provider','k'*32,transport=lambda payload:transport('medication',payload))
        client=TestClient(create_app(self.repo,auth,templates={'outpatient_note.western_medicine@1.0.0':self.policy},
            allowed_origin='http://testserver',connotation_qc=qc,medication_check=med))
        return client,{'Authorization':'Bearer '+token},qc

    def qc_fixture(self,mode):
        ident,current=self.ready()
        if mode=='medication':
            field=dict(field_key='plan.medications.name',value=dict(kind='text',text='合成药名'),
                polarity='affirmed',certainty='stated',temporal_context='planned')
            current=self.service.change(self.actor,ident,'create-medication',dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],fields=[field]))
        path={'connotation':'connotation-qc','field':'connotation-qc/field','medication':'medication-check'}[mode]
        payload=dict(base_revision=current['snapshot']['revision'])
        if mode=='field':payload.update(field_key='chief_complaint',fact_id=current['snapshot']['facts'][0]['fact_id'],text='咳嗽')
        return ident,current,f'/api/drafts/{ident}/'+path,payload

    @staticmethod
    def reply(path,payload):
        if path=='medication':return 200,{'findings':[],'rulesetVersion':'synthetic','reviewed':False}
        if path=='/v1/qc/incremental':return 200,{'findings':[]}
        if path=='/v1/qc/disposition':return 200,{'disposition_id':payload['disposition_id']}
        return 200,{'trace_id':'synthetic-trace','t0':{'findings':[],'constraints_evaluated':1},
                    't1':{'findings':[dict(constraint_id='synthetic.rule',tier='T1',severity='WARNING',message='synthetic warning',evidence=[])]}}

    def test_external_qc_delayed_result_is_stale_and_provider_wait_has_no_draft_lock(self):
        from unicare_scribe.application.external_qc import working_copy_hash
        for mode in ('connotation','field','medication'):
            ident,current,url,payload=_ExternalQCReturnTests.qc_fixture(self,mode);calls=[];changes=[]
            def transport(path,data):
                calls.append(path)
                # A separate connection can edit while the provider is running.
                changes.append(self.service.change(self.actor,ident,'edit',self.edit_request(current)))
                return _ExternalQCReturnTests.reply(path,data)
            client,headers,_=_ExternalQCReturnTests.qc_client(self,transport)
            with client:
                response=client.post(url,headers=headers,json=payload)
            self.assertEqual(response.status_code,200,response.text);report=response.json()
            self.assertEqual((report['revision'],report['current_revision'],report['freshness']),
                (current['snapshot']['revision'],changes[0]['snapshot']['revision'],'stale'))
            self.assertEqual(report['body_hash'],current['snapshot']['body_hash']);self.assertTrue(report['advisory_only'])
            self.assertEqual(len(calls),1)
            self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],changes[0]['snapshot'])
            self.assertEqual(self.repo.read(self.actor,ident)['qc'],changes[0]['qc'])
            if mode=='field':self.assertEqual(report['working_copy_hash'],working_copy_hash(payload))

    def test_external_qc_delayed_result_denied_after_delete_expiry_or_membership_revocation(self):
        for mode in ('connotation','field','medication'):
            for action,status,code in [('delete',410,'draft_expired'),('expire',410,'draft_expired'),('revoke',403,'forbidden')]:
                ident,current,url,payload=_ExternalQCReturnTests.qc_fixture(self,mode);calls=[]
                def transport(path,data):
                    calls.append(path)
                    if action=='delete':self.repo.delete_draft(self.actor,ident)
                    else:
                        with self.engine.begin() as c:
                            if action=='expire':
                                d=self.repo.t['drafts'];c.execute(update(d).where(d.c.id==ident).values(expires_at=func.clock_timestamp()-text("interval '1 second'")))
                            else:
                                m=self.repo.t['memberships'];c.execute(update(m).where(m.c.workspace_id==self.actor.workspace_id,
                                    m.c.doctor_id==self.actor.doctor_id).values(active=False))
                    return _ExternalQCReturnTests.reply(path,data)
                client,headers,qc=_ExternalQCReturnTests.qc_client(self,transport)
                try:
                    with client:response=client.post(url,headers=headers,json=payload)
                    self.assertEqual(response.status_code,status,response.text)
                    self.assertEqual(response.json(),{'error':{'code':code}});self.assertEqual(len(calls),1)
                    self.assertNotIn(current['snapshot']['facts'][0]['value']['text'],str(qc.runs))
                finally:
                    if action=='revoke':
                        with self.engine.begin() as c:
                            m=self.repo.t['memberships'];c.execute(update(m).where(m.c.workspace_id==self.actor.workspace_id,
                                m.c.doctor_id==self.actor.doctor_id).values(active=True))

    def test_external_qc_failure_never_changes_local_qc_or_confirmation_and_reads_are_silent(self):
        for mode in ('connotation','field','medication'):
            ident,current,url,payload=_ExternalQCReturnTests.qc_fixture(self,mode);calls=[]
            s=current['snapshot'];fields=['chief_complaint','diagnosis.name','plan.advice']
            output=self.service.prepare(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],device_id=self.device,field_keys=fields))
            def transport(path,data):
                calls.append(path);raise OSError('synthetic confidential provider detail')
            client,headers,_=_ExternalQCReturnTests.qc_client(self,transport)
            with client:
                client.get('/api/bootstrap',headers=headers);client.get(f'/api/drafts/{ident}',headers=headers)
                self.assertEqual(calls,[])
                response=client.post(url,headers=headers,json=payload)
            self.assertEqual(response.status_code,503,response.text)
            expected='medcheck_unavailable' if mode=='medication' else 'qc_unavailable'
            self.assertEqual(response.json(),{'error':{'code':expected}});self.assertEqual(len(calls),1)
            self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],s)
            self.assertEqual(self.repo.read(self.actor,ident)['qc'],current['qc'])
            confirmed=self.service.confirm(self.actor,ident,dict(request_id=str(uuid4()),revision=s['revision'],body_hash=s['body_hash'],
                qc_run_id=current['qc']['qc_run_id'],prepared_output_id=output['prepared_output_id'],resolutions=[]))
            self.assertEqual(confirmed['revision'],s['revision'])

    def test_external_qc_disposition_stays_bound_to_old_report_and_rechecks_access_after_wait(self):
        ident,current=self.ready();blocked=[False];calls=[]
        def transport(path,data):
            calls.append(path)
            if path=='/v1/qc/disposition' and blocked[0]:
                with self.engine.begin() as c:
                    m=self.repo.t['memberships'];c.execute(update(m).where(m.c.workspace_id==self.actor.workspace_id,
                        m.c.doctor_id==self.actor.doctor_id).values(active=False))
            return _ExternalQCReturnTests.reply(path,data)
        client,headers,_=_ExternalQCReturnTests.qc_client(self,transport)
        with client:
            report=client.post(f'/api/drafts/{ident}/connotation-qc',headers=headers,json=dict(base_revision=current['snapshot']['revision']))
            self.assertEqual(report.status_code,200,report.text)
            changed=self.service.change(self.actor,ident,'edit',self.edit_request(current))
            payload=dict(request_id=str(uuid4()),trace_id=report.json()['trace_id'],constraint_id='synthetic.rule',tier='T1',decision='accepted',reason_code='confirmed')
            response=client.post(f'/api/drafts/{ident}/connotation-qc/disposition',headers=headers,json=payload)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual((response.json()['revision'],response.json()['current_revision'],response.json()['freshness']),
                             (current['snapshot']['revision'],changed['snapshot']['revision'],'stale'))
            self.assertEqual(self.repo.read(self.actor,ident)['snapshot'],changed['snapshot'])
            blocked[0]=True
            response=client.post(f'/api/drafts/{ident}/connotation-qc/disposition',headers=headers,json={**payload,'request_id':str(uuid4())})
            self.assertEqual(response.status_code,403,response.text)
            self.assertEqual(response.json(),{'error':{'code':'forbidden'}})
        self.assertEqual(calls,['/v1/qc/text','/v1/qc/disposition','/v1/qc/disposition'])

for _name,_value in list(vars(_ExternalQCReturnTests).items()):
    if _name.startswith('test_'):setattr(TestPostgres,_name,_value)
