"""Template and review lifecycle regressions; no database/authentication claim."""
import copy
import json
from pathlib import Path
from uuid import uuid4
from unittest import TestCase
import _bootstrap
from unicare_scribe.contracts import ContractError
from unicare_scribe.domain.facts import FactError
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.editing import apply_edits
from unicare_scribe.domain.review import review_facts, exclude_source
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.rendering import prepare_output, render
from unicare_scribe.qc.f1 import run_qc, mechanical_checks_passed
from unicare_scribe.template import resolve, apply_overlay, compute_hash
from unicare_scribe.errors import TemplateResolutionError

ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'templates/base/outpatient_note.western_medicine'
OVERLAY=ROOT/'templates/overlays/example-hospital/outpatient_note.western_medicine'


class TestF1Review(TestCase):
    def setUp(self):
        self.actor=str(uuid4())
        self.base=compile_policy(resolve(BASE))
        self.hospital=compile_policy(resolve(BASE,OVERLAY))
        source=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        self.source=source
        self.candidates=[]
        for i,f in enumerate(source['facts']):
            c={k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            c.update(candidate_id=str(i),candidate_item_key='diagnosis' if f['item_id'] else None)
            self.candidates.append(c)

    def start(self,policy=None,omit_last=False):
        s=self.source;policy=policy or self.base
        return process_initial(s['draft_id'],1,'test-bundle',s['visit_type'],s['expires_at'],s['sources'],
                {'base_revision':1,'candidates':self.candidates[:-1] if omit_last else self.candidates},policy=policy)

    def review(self,snapshot,policy=None,ids=None):
        request=dict(request_id=str(uuid4()),base_revision=snapshot['revision'],
                     fact_ids=ids if ids is not None else [f['fact_id'] for f in snapshot['facts']])
        return review_facts(snapshot,request,actor_id=self.actor,policy=policy or self.base)

    def exclusion(self,snapshot,evidence):
        return dict(request_id=str(uuid4()),base_revision=snapshot['revision'],evidence=evidence,reason='医生确认该片段不用于本次草稿')

    def test_base_review_can_finish_pure_checks(self):
        initial=self.start();self.assertFalse(mechanical_checks_passed(initial['qc'],policy=self.base))
        done=self.review(initial['snapshot'])
        self.assertTrue(mechanical_checks_passed(done['qc'],policy=self.base))
        self.assertEqual(done['snapshot']['body'],initial['snapshot']['body'])
        self.assertEqual(done['snapshot']['revision'],3)
        self.assertTrue(done['invalidate_confirmations'])
        self.assertFalse(mechanical_checks_passed(done['qc']))

    def test_overlay_changes_order_and_label_and_requires_history(self):
        initial=self.start(self.hospital)
        body=initial['snapshot']['body']
        self.assertLess(body.index('诊断：'),body.index('查体：'))
        self.assertIn('诊疗意见·建议：多喝水',body)
        done=self.review(initial['snapshot'],self.hospital)
        self.assertFalse(mechanical_checks_passed(done['qc'],policy=self.hospital))
        self.assertTrue(any(f['rule_id']=='f1.template@1' and f['severity']=='BLOCK'
                            and f['code']=='template_required_missing' and f['field_keys']==['past_history']
                            for f in done['qc']['findings']))

    def test_supplied_history_satisfies_overlay(self):
        s=self.source
        s['sources'][0]['segments'].append(dict(segment_id='history',text='无既往病史'))
        c=copy.deepcopy(self.candidates[0]);c.update(candidate_id='history',field_key='past_history',polarity='denied')
        c['value']['text']='无既往病史';c['evidence'][0].update(segment_id='history',start=0,end=5)
        self.candidates.append(c)
        done=self.review(self.start(self.hospital)['snapshot'],self.hospital)
        self.assertTrue(mechanical_checks_passed(done['qc'],policy=self.hospital))

    def test_review_does_not_clear_source_omission_or_required_plan(self):
        done=self.review(self.start(omit_last=True)['snapshot'])
        self.assertFalse(mechanical_checks_passed(done['qc'],policy=self.base))
        blocking={f['rule_id'] for f in done['qc']['findings'] if f['severity']=='BLOCK'}
        self.assertIn('f1.coverage@1',blocking);self.assertIn('f1.template@1',blocking)

    def test_explicit_exclusion_only_resolves_unassigned_source(self):
        self.source['sources'][0]['segments'].append(dict(segment_id='aside',text='手机快没电了'))
        done=self.review(self.start()['snapshot'])
        snapshot=done['snapshot'];unassigned=next(c for c in snapshot['source_coverage'] if c['status']=='unassigned')
        original=copy.deepcopy(snapshot)
        result=exclude_source(snapshot,self.exclusion(snapshot,unassigned['evidence']),actor_id=self.actor,policy=self.base)
        self.assertTrue(mechanical_checks_passed(result['qc'],policy=self.base))
        self.assertEqual(snapshot,original)
        excluded=[c for c in result['snapshot']['source_coverage'] if c['status']=='doctor_excluded']
        self.assertEqual(len(excluded),1);self.assertTrue(excluded[0]['doctor_event_id'])

    def test_cannot_exclude_existing_facts(self):
        snapshot=self.start()['snapshot'];ev=snapshot['facts'][0]['evidence'][0]
        with self.assertRaisesRegex(FactError,'cannot_exclude_extracted_fact'):
            exclude_source(snapshot,self.exclusion(snapshot,ev),actor_id=self.actor,policy=self.base)

    def test_cannot_forge_coverage_exclusion_without_event(self):
        snapshot=self.start(omit_last=True)['snapshot']
        item=next(c for c in snapshot['source_coverage'] if c['status']=='unassigned')
        item.update(status='doctor_excluded',doctor_event_id=str(uuid4()))
        self.assertEqual(run_qc(snapshot,policy=self.base)['status'],'failed')

    def test_review_flags_alone_cannot_pass(self):
        snapshot=self.start()['snapshot']
        for fact in snapshot['facts']:fact['review_status']='reviewed'
        self.assertFalse(mechanical_checks_passed(run_qc(snapshot,policy=self.base),policy=self.base))

    def test_changed_fact_invalidates_review_other_facts_keep_it(self):
        snapshot=self.review(self.start()['snapshot'])['snapshot']
        f=snapshot['facts'][0]
        replacement={k:copy.deepcopy(f[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement['value']['text']='咳嗽五天'
        request=dict(request_id=str(uuid4()),base_revision=snapshot['revision'],edits=[dict(op='replace',fact_id=f['fact_id'],item_id=f['item_id'],replacement=replacement)])
        changed=apply_edits(snapshot,request,policy=self.base)
        warnings=[x for x in changed['qc']['findings'] if x['rule_id']=='f1.review@1']
        self.assertEqual(warnings[0]['fact_ids'],[f['fact_id']])
        reviewed=self.review(changed['snapshot'],ids=[f['fact_id']])
        self.assertTrue(mechanical_checks_passed(reviewed['qc'],policy=self.base))
        # Authenticated edit operation can record its own explicit review evidence.
        changed=apply_edits(snapshot,request,actor_id=self.actor,policy=self.base)
        self.assertTrue(mechanical_checks_passed(changed['qc'],policy=self.base))

    def test_wrong_or_missing_template_never_passes(self):
        snapshot=self.review(self.start()['snapshot'])['snapshot']
        self.assertFalse(mechanical_checks_passed(run_qc(snapshot)))
        self.assertEqual(run_qc(snapshot,policy=self.hospital)['status'],'failed')
        with self.assertRaisesRegex(FactError,'template_binding_mismatch'):
            self.review(snapshot,self.hospital)

    def test_review_records_do_not_transfer_to_new_template(self):
        snapshot=self.review(self.start()['snapshot'])['snapshot']
        snapshot['template_hash']=self.hospital.template_hash
        rendered=render(snapshot['facts'],policy=self.hospital)
        snapshot.update(body=rendered['body'],body_hash=rendered['body_hash'])
        qc=run_qc(snapshot,policy=self.hospital)
        self.assertTrue(any(f['rule_id']=='f1.review@1' for f in qc['findings']))

    def test_review_stale_busy_and_actor_spoof_rejected(self):
        snapshot=self.start()['snapshot'];req=dict(request_id=str(uuid4()),base_revision=1,fact_ids=[snapshot['facts'][0]['fact_id']])
        with self.assertRaisesRegex(FactError,'stale_revision'):
            review_facts(snapshot,req,actor_id=self.actor,policy=self.base)
        req['base_revision']=snapshot['revision']
        with self.assertRaisesRegex(FactError,'input_active'):
            review_facts(snapshot,req,actor_id=self.actor,policy=self.base,active_input=True)
        req['actor_id']=self.actor
        with self.assertRaises(ContractError):review_facts(snapshot,req,actor_id=self.actor,policy=self.base)

    def test_bad_template_defaults_phrases_and_boolean_rejected(self):
        t=resolve(BASE);t.fields['past_history']['default']='无特殊';t.effective_hash=compute_hash(t)
        with self.assertRaisesRegex(FactError,'clinical_template_default'):compile_policy(t)
        t=resolve(BASE);apply_overlay(t,{'ops':[dict(op='set_phrase',section='plan',key='follow_up',value='三天后复诊')]});t.effective_hash=compute_hash(t)
        with self.assertRaisesRegex(FactError,'unsafe_phrase_override'):compile_policy(t)
        with self.assertRaises(TemplateResolutionError):
            apply_overlay(resolve(BASE),{'ops':[dict(op='set_required',field='past_history',value='false')]})

    def test_overlay_base_binding_and_mutation_checked(self):
        with self.assertRaises(TemplateResolutionError):apply_overlay(resolve(BASE),{'base':'different@1','ops':[]})
        t=resolve(BASE);t.fields['plan']['label']='changed'
        with self.assertRaisesRegex(FactError,'template_mutated'):compile_policy(t)

    def test_bound_prepared_output_uses_template_labels(self):
        snapshot=self.review(self.start()['snapshot'])['snapshot']
        req=dict(request_id=str(uuid4()),revision=snapshot['revision'],device_id=str(uuid4()),field_keys=['plan.advice'])
        output=prepare_output(snapshot,req,prepared_output_id=str(uuid4()),host_profile='fixture',host_profile_version='1',expires_at='2026-09-12T00:05:00Z',policy=self.base)
        self.assertEqual(output['final_utf8'],'处置·建议：多喝水')
        with self.assertRaisesRegex(FactError,'template_binding_mismatch'):
            prepare_output(snapshot,req,prepared_output_id=str(uuid4()),host_profile='fixture',host_profile_version='1',expires_at='2026-09-12T00:05:00Z')

    def test_doctor_can_fill_missing_required_history(self):
        from unicare_scribe.domain.review import add_facts
        current=self.review(self.start(self.hospital)['snapshot'],self.hospital)
        request=dict(request_id=str(uuid4()),base_revision=current['snapshot']['revision'],facts=[dict(
            field_key='past_history',item_id=None,value=dict(kind='text',text='无既往病史'),
            polarity='denied',certainty='stated',temporal_context='historical')])
        result=add_facts(current['snapshot'],request,actor_id=self.actor,policy=self.hospital)
        self.assertTrue(mechanical_checks_passed(result['qc'],policy=self.hospital))
        added=result['snapshot']['facts'][-1]
        self.assertEqual(added['source'],'doctor_edited');self.assertEqual(added['evidence'],[])
        self.assertEqual(result['snapshot']['review_events'][-1]['actor_id'],self.actor)
        self.assertEqual(result['snapshot']['expires_at'],current['snapshot']['expires_at'])
        request['base_revision']=result['snapshot']['revision'];request['request_id']=str(uuid4())
        with self.assertRaisesRegex(FactError,'duplicate_fact_slot'):
            add_facts(result['snapshot'],request,actor_id=self.actor,policy=self.hospital)

    def test_empty_draft_repair_keeps_source_omissions_blocking(self):
        from unicare_scribe.domain.review import add_facts
        self.candidates=[]
        empty=self.start()
        self.assertEqual(empty['snapshot']['body'],'')
        request=dict(request_id=str(uuid4()),base_revision=2,facts=[dict(field_key='diagnosis.name',
            item_id=None,value=dict(kind='text',text='待明确'),polarity='affirmed',certainty='suspected',temporal_context='current')])
        added=add_facts(empty['snapshot'],request,actor_id=self.actor,policy=self.base)
        self.assertIsNotNone(added['snapshot']['facts'][0]['item_id'])
        self.assertFalse(mechanical_checks_passed(added['qc'],policy=self.base))
        self.assertTrue(any(f['rule_id']=='f1.coverage@1' and f['severity']=='BLOCK' for f in added['qc']['findings']))
        request['facts'][0]['item_id']=str(uuid4())
        with self.assertRaisesRegex(FactError,'invalid_new_item_identity'):
            add_facts(empty['snapshot'],request,actor_id=self.actor,policy=self.base)

    def test_added_medication_attributes_require_current_name(self):
        from unicare_scribe.domain.review import add_facts
        current=self.start()['snapshot']
        value=dict(field_key='plan.medications.dose',item_id=str(uuid4()),value=dict(kind='text',text='测试剂量'),
            polarity='affirmed',certainty='stated',temporal_context='planned')
        request=dict(request_id=str(uuid4()),base_revision=current['revision'],facts=[value])
        with self.assertRaisesRegex(FactError,'medication_name_missing'):
            add_facts(current,request,actor_id=self.actor,policy=self.base)
        value['field_key']='plan.medications.name';value['item_id']=None;value['value']['text']='测试药物'
        named=add_facts(current,request,actor_id=self.actor,policy=self.base)['snapshot']
        value['field_key']='plan.medications.dose';value['item_id']=named['facts'][-1]['item_id']
        value['value']['text']='测试剂量';request.update(request_id=str(uuid4()),base_revision=named['revision'])
        result=add_facts(named,request,actor_id=self.actor,policy=self.base)
        self.assertEqual(result['snapshot']['facts'][-1]['item_id'],named['facts'][-1]['item_id'])

    def test_empty_draft_manual_repair_can_finish_after_explicit_source_review(self):
        from unicare_scribe.domain.review import add_facts
        self.candidates=[]
        empty=self.start()['snapshot']
        request=dict(request_id=str(uuid4()),base_revision=empty['revision'],facts=[
            {k:copy.deepcopy(f[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
            for f in self.source['facts']])
        for value in request['facts']:value['item_id']=None
        result=add_facts(empty,request,actor_id=self.actor,policy=self.base)
        self.assertFalse(mechanical_checks_passed(result['qc'],policy=self.base))
        for span in empty['source_coverage']:
            s=result['snapshot']
            result=exclude_source(s,self.exclusion(s,span['evidence']),actor_id=self.actor,policy=self.base)
        self.assertTrue(mechanical_checks_passed(result['qc'],policy=self.base))
        self.assertEqual(result['snapshot']['sources'],empty['sources'])

    def test_text_and_semantic_edit_update_state_and_review_atomically(self):
        from unicare_scribe.domain.review_events import reviewed_fact_ids
        snapshot=self.review(self.start()['snapshot'])['snapshot']
        before=copy.deepcopy(snapshot);fact=snapshot['facts'][0]
        replacement={k:copy.deepcopy(fact[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement.update(value=dict(kind='text',text='既往无咳嗽'),polarity='denied',certainty='stated',temporal_context='historical')
        request=dict(request_id=str(uuid4()),base_revision=snapshot['revision'],edits=[dict(op='replace',fact_id=fact['fact_id'],item_id=fact['item_id'],replacement=replacement)])
        result=apply_edits(snapshot,request,actor_id=self.actor,policy=self.base)['snapshot']
        changed=next(f for f in result['facts'] if f['fact_id']==fact['fact_id'])
        self.assertEqual(changed['value']['text'],'既往无咳嗽')
        self.assertEqual((changed['polarity'],changed['certainty'],changed['temporal_context']),('denied','stated','historical'))
        self.assertEqual(changed['evidence'],fact['evidence'])
        self.assertEqual(changed['source'],'doctor_edited')
        self.assertIn(changed['fact_id'],reviewed_fact_ids(result))
        self.assertEqual(next(s for s in result['field_states'] if fact['fact_id'] in s['fact_ids'])['state'],'explicitly_denied')
        self.assertEqual(snapshot,before)
        self.assertEqual(result['facts'][1:],before['facts'][1:])
        self.assertEqual(result['revision'],before['revision']+1)
