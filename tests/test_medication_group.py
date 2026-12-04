"""Medication object edits preserve source, scope and atomic revision boundaries."""
import copy
import json
from pathlib import Path
from uuid import uuid4
from unittest import TestCase
import _bootstrap
from unicare_scribe.contracts import ContractError
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.review import review_facts
from unicare_scribe.domain.medication import edit_medication,delete_medication
from unicare_scribe.domain.review_events import reviewed_fact_ids
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.template import resolve

ROOT=Path(__file__).resolve().parents[1]


class TestMedicationGroup(TestCase):
    def setUp(self):
        self.actor=str(uuid4());self.policy=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        fixture=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        source=copy.deepcopy(fixture['sources'][0]);source['segments']=[];candidates=[]
        for group in ('a','b'):
            for slot,value in [('name','测试药物'),('dose','测试剂量'+group),('frequency','测试频次'+group)]:
                segment=group+'_'+slot;source['segments'].append(dict(segment_id=segment,text=value))
                candidates.append(dict(candidate_id=segment,candidate_item_key=group,field_key='plan.medications.'+slot,
                    value=dict(kind='text',text=value),polarity='affirmed',certainty='stated',temporal_context='planned',
                    evidence=[dict(draft_id=fixture['draft_id'],source_id=source['source_id'],source_revision=1,segment_id=segment,start=0,end=len(value))]))
        initial=process_initial(fixture['draft_id'],1,'test@1','first',fixture['expires_at'],[source],dict(base_revision=1,candidates=candidates),policy=self.policy)['snapshot']
        self.snapshot=review_facts(initial,dict(request_id=str(uuid4()),base_revision=2,fact_ids=[f['fact_id'] for f in initial['facts']]),actor_id=self.actor,policy=self.policy)['snapshot']
        self.item=self.snapshot['facts'][0]['item_id'];self.other=self.snapshot['facts'][3:]

    def request(self):
        return dict(request_id=str(uuid4()),base_revision=self.snapshot['revision'],item_id=self.item,
            fields=[{k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context')}
                for f in self.snapshot['facts'] if f['item_id']==self.item])

    def edit(self,req):return edit_medication(self.snapshot,req,actor_id=self.actor,policy=self.policy)

    def test_edit_and_add_attributes_once_preserves_other_same_named_medication(self):
        req=self.request();req['fields'][1]['value']=dict(kind='quantity',decimal='2',unit='测试单位')
        req['fields'].append(dict(field_key='plan.medications.duration',value=dict(kind='text',text='测试疗程'),polarity='unspecified',certainty='stated',temporal_context='planned'))
        old=copy.deepcopy(self.snapshot);result=self.edit(req)['snapshot']
        self.assertEqual(result['revision'],old['revision']+1);self.assertEqual(self.snapshot,old)
        self.assertEqual([f for f in result['facts'] if f['item_id']!=self.item],self.other)
        group=[f for f in result['facts'] if f['item_id']==self.item]
        self.assertEqual(group[0],old['facts'][0]);self.assertEqual(group[2],old['facts'][2])
        self.assertEqual(group[1]['fact_id'],old['facts'][1]['fact_id']);self.assertEqual(group[1]['evidence'],old['facts'][1]['evidence'])
        self.assertEqual(group[3]['evidence'],[])
        self.assertEqual({f['fact_id'] for f in group},set(reviewed_fact_ids(result))&{f['fact_id'] for f in group})
        self.assertEqual(len(result['review_events'][-1]['fact_reviews']),2)

    def test_whole_delete_removes_all_attributes_and_reopens_only_its_source(self):
        req=self.request();req.pop('fields')
        result=delete_medication(self.snapshot,req,actor_id=self.actor,policy=self.policy)['snapshot']
        self.assertEqual(result['facts'],self.other)
        unassigned=[c for c in result['source_coverage'] if c['status']=='unassigned']
        self.assertEqual(len(unassigned),3)
        self.assertTrue(all(c['evidence']['segment_id'].startswith('a_') for c in unassigned))
        self.assertFalse(any(c['status']=='doctor_excluded' for c in result['source_coverage']))
        self.assertEqual(result['expires_at'],self.snapshot['expires_at'])

    def test_clear_one_attribute_keeps_name_and_other_attributes(self):
        req=self.request();req['fields']=req['fields'][:2]
        result=self.edit(req)['snapshot']
        self.assertEqual(len(result['facts']),5)
        self.assertEqual([c['evidence']['segment_id'] for c in result['source_coverage'] if c['status']=='unassigned'],['a_frequency'])

    def test_missing_name_duplicate_fields_foreign_item_and_non_medication_rejected(self):
        for variant in ('name','duplicate','item','field','identity'):
            req=self.request()
            if variant=='name':req['fields']=req['fields'][1:]
            if variant=='duplicate':req['fields'].append(copy.deepcopy(req['fields'][0]))
            if variant=='item':req['item_id']=str(uuid4())
            if variant=='field':req['fields'][1]['field_key']='past_history'
            if variant=='identity':req['fields'][0]['item_id']=self.other[0]['item_id']
            with self.subTest(variant=variant),self.assertRaises(ContractError):self.edit(req)

    def test_stale_active_input_and_invalid_quantity_leave_original_unchanged(self):
        old=copy.deepcopy(self.snapshot);req=self.request();req['base_revision']-=1
        with self.assertRaises(ContractError):self.edit(req)
        req=self.request()
        with self.assertRaises(ContractError):edit_medication(self.snapshot,req,actor_id=self.actor,policy=self.policy,active_input=True)
        req['fields'][1]['value']=dict(kind='quantity',decimal='invalid',unit='test')
        with self.assertRaises(ContractError):self.edit(req)
        self.assertEqual(self.snapshot,old)

    def test_create_group_assigns_one_new_identity_and_one_review_event(self):
        from unicare_scribe.domain.medication import create_medication
        request=self.request();request.pop('item_id')
        before=copy.deepcopy(self.snapshot)
        result=create_medication(self.snapshot,request,actor_id=self.actor,policy=self.policy)['snapshot']
        added=result['facts'][len(before['facts']):]
        self.assertEqual(len(added),3)
        self.assertEqual(len({f['item_id'] for f in added}),1)
        self.assertNotIn(added[0]['item_id'],{f['item_id'] for f in before['facts']})
        self.assertEqual(len({f['fact_id'] for f in added}),3)
        self.assertTrue(all(f['source']=='doctor_edited' and f['evidence']==[] for f in added))
        self.assertEqual(result['facts'][:len(before['facts'])],before['facts'])
        self.assertEqual(result['revision'],before['revision']+1)
        self.assertEqual(result['expires_at'],before['expires_at'])
        self.assertEqual(result['source_coverage'],before['source_coverage'])
        self.assertEqual({f['fact_id'] for f in added},{r['fact_id'] for r in result['review_events'][-1]['fact_reviews']})
        self.assertEqual(self.snapshot,before)

    def test_create_name_only_does_not_invent_missing_attributes(self):
        from unicare_scribe.domain.medication import create_medication
        request=self.request();request.pop('item_id');request['fields']=request['fields'][:1]
        result=create_medication(self.snapshot,request,actor_id=self.actor,policy=self.policy)['snapshot']
        self.assertEqual(len(result['facts']),len(self.snapshot['facts'])+1)
        self.assertEqual(result['facts'][-1]['field_key'],'plan.medications.name')

    def test_create_rejects_missing_name_duplicate_or_forged_identity(self):
        from unicare_scribe.domain.medication import create_medication
        for variant in ('name','duplicate','identity','stale','actor'):
            request=self.request();request.pop('item_id')
            if variant=='name':request['fields']=request['fields'][1:]
            if variant=='duplicate':request['fields'].append(copy.deepcopy(request['fields'][0]))
            if variant=='identity':request['item_id']=self.item
            if variant=='stale':request['base_revision']-=1
            if variant=='actor':request['actor_id']=str(uuid4())
            with self.subTest(variant=variant),self.assertRaises(ContractError):
                create_medication(self.snapshot,request,actor_id=self.actor,policy=self.policy)

    def deleted_group(self):
        request=self.request();request.pop('fields')
        deleted=delete_medication(self.snapshot,request,actor_id=self.actor,policy=self.policy)['snapshot']
        undo=dict(request_id=str(uuid4()),base_revision=deleted['revision'],delete_request_id=request['request_id'])
        return deleted,undo

    def test_undo_restores_original_identity_provenance_and_review_without_reverting_other_edits(self):
        from unicare_scribe.domain.medication import restore_medication
        deleted,undo=self.deleted_group()
        other=self.request();other.update(request_id=str(uuid4()),base_revision=deleted['revision'],item_id=self.other[0]['item_id'])
        other['fields']=[{k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context')} for f in self.other]
        other['fields'][1]['value']['text']='另一条药的后续修改'
        current=edit_medication(deleted,other,actor_id=self.actor,policy=self.policy)['snapshot'];undo['base_revision']=current['revision']
        result=restore_medication(current,undo,before=self.snapshot,deleted=deleted,item_id=self.item,policy=self.policy)['snapshot']
        self.assertEqual([f for f in result['facts'] if f['item_id']==self.item],self.snapshot['facts'][:3])
        self.assertEqual([f for f in result['facts'] if f['item_id']!=self.item],current['facts'])
        self.assertEqual(result['source_coverage'],self.snapshot['source_coverage'])
        self.assertEqual(result['review_events'],current['review_events'])
        self.assertEqual(result['expires_at'],self.snapshot['expires_at'])
        self.assertEqual(result['revision'],current['revision']+1)

    def test_undo_rejects_source_exclusion_reassignment_and_reappearing_item(self):
        from unicare_scribe.domain.medication import restore_medication
        from unicare_scribe.domain.review import exclude_source,assign_source
        deleted,undo=self.deleted_group();ref=next(c['evidence'] for c in deleted['source_coverage'] if c['status']=='unassigned')
        exclude=dict(request_id=str(uuid4()),base_revision=deleted['revision'],evidence=ref,reason='显式排除')
        excluded=exclude_source(deleted,exclude,actor_id=self.actor,policy=self.policy)['snapshot']
        assign=dict(request_id=str(uuid4()),base_revision=deleted['revision'],evidence=ref,field_key='past_history',polarity='unspecified',certainty='unspecified',temporal_context='unspecified')
        assigned=assign_source(deleted,assign,actor_id=self.actor,policy=self.policy)['snapshot']
        reappeared=copy.deepcopy(deleted);reappeared['facts'].append(copy.deepcopy(self.snapshot['facts'][0]))
        for current in (excluded,assigned,reappeared):
            undo['base_revision']=current['revision']
            with self.assertRaises(ContractError):restore_medication(current,undo,before=self.snapshot,deleted=deleted,item_id=self.item,policy=self.policy)

    def test_undo_does_not_grant_review_to_original_pending_facts(self):
        from unicare_scribe.domain.medication import restore_medication
        self.snapshot['facts'][0]['review_status']='pending'
        deleted,undo=self.deleted_group()
        result=restore_medication(deleted,undo,before=self.snapshot,deleted=deleted,item_id=self.item,policy=self.policy)
        self.assertEqual(result['snapshot']['facts'][0]['review_status'],'pending')
        self.assertTrue(any(f['rule_id']=='f1.review@1' for f in result['qc']['findings']))
