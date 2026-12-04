import copy
import json
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from unicare_scribe.domain.review import revise_source
from unicare_scribe.domain.append import append_source
from unicare_scribe.domain.editing import apply_edits
from unicare_scribe.domain.review_events import reviewed_fact_ids
from unicare_scribe.contracts import ContractError


class TestReviseSource(TestCase):
    def setUp(self):
        self.actor=str(uuid4())
        base=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        source=copy.deepcopy(base['sources'][0]);source['source_id']=str(uuid4());source['segments']=[{'segment_id':'fix','text':'更正为五天'}]
        self.snapshot=append_source(base,source,{'base_revision':base['revision'],'candidates':[]})['snapshot']
        evidence=next(c['evidence'] for c in self.snapshot['source_coverage'] if c['evidence']['source_id']==source['source_id'])
        self.fact=self.snapshot['facts'][0]
        self.request=dict(request_id=str(uuid4()),base_revision=self.snapshot['revision'],fact_id=self.fact['fact_id'],evidence=evidence,
            value={'kind':'text','text':'咳嗽五天'},polarity='affirmed',certainty='stated',temporal_context='current')

    def test_revision_records_source_relation_without_exclusion_or_fabricated_quote(self):
        before=copy.deepcopy(self.snapshot)
        result=revise_source(self.snapshot,self.request,actor_id=self.actor);s=result['snapshot']
        fact=next(f for f in s['facts'] if f['fact_id']==self.fact['fact_id'])
        self.assertEqual(fact['value']['text'],'咳嗽五天');self.assertEqual(fact['evidence'],self.fact['evidence'])
        self.assertIn(fact['fact_id'],reviewed_fact_ids(s))
        coverage=next(c for c in s['source_coverage'] if c['evidence']==self.request['evidence'])
        self.assertEqual(coverage['status'],'doctor_revised');self.assertEqual(coverage['fact_ids'],[fact['fact_id']])
        self.assertEqual(coverage['doctor_event_id'],self.request['request_id'])
        self.assertEqual(s['sources'],before['sources']);self.assertEqual(self.snapshot,before)
        self.assertTrue(result['invalidate_confirmations'])

    def test_changed_source_target_or_client_forged_fields_rejected(self):
        for delta in ({'fact_id':str(uuid4())},{'base_revision':999},{'actor_id':str(uuid4())},{'item_id':str(uuid4())}):
            with self.subTest(delta=delta),self.assertRaises(ContractError):revise_source(self.snapshot,{**self.request,**delta},actor_id=self.actor)
        for key,value in [('draft_id',str(uuid4())),('source_revision',999),('start',1)]:
            req=copy.deepcopy(self.request);req['evidence'][key]=value
            with self.assertRaises(ContractError):revise_source(self.snapshot,req,actor_id=self.actor)

    def test_same_span_cannot_be_consumed_twice_and_deleting_target_reopens_it(self):
        s=revise_source(self.snapshot,self.request,actor_id=self.actor)['snapshot']
        again={**self.request,'request_id':str(uuid4()),'base_revision':s['revision']}
        with self.assertRaisesRegex(ContractError,'source_span_changed'):revise_source(s,again,actor_id=self.actor)
        result=apply_edits(s,dict(request_id=str(uuid4()),base_revision=s['revision'],edits=[dict(op='remove',
            fact_id=self.fact['fact_id'],item_id=self.fact['item_id'])]),actor_id=self.actor)
        entry=next(c for c in result['snapshot']['source_coverage'] if c['evidence']==self.request['evidence'])
        self.assertEqual(entry['status'],'unassigned')


    def test_removing_neighbor_does_not_erase_correction_span_boundaries(self):
        base=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        source=copy.deepcopy(self.snapshot['sources'][-1])
        prefix={**self.request['evidence'],'end':2}
        candidate=dict(candidate_id='neighbor',candidate_item_key=None,field_key='smoking_history',value={'kind':'text','text':'更正'},
            polarity='unspecified',certainty='unspecified',temporal_context='unspecified',evidence=[prefix])
        s=append_source(base,source,{'base_revision':base['revision'],'candidates':[candidate]})['snapshot']
        ref=next(c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'] and c['status']=='unassigned')
        request={**self.request,'base_revision':s['revision'],'evidence':ref}
        s=revise_source(s,request,actor_id=self.actor)['snapshot']
        neighbor=next(f for f in s['facts'] if f['field_key']=='smoking_history')
        s=apply_edits(s,dict(request_id=str(uuid4()),base_revision=s['revision'],edits=[dict(op='remove',fact_id=neighbor['fact_id'],item_id=None)]),actor_id=self.actor)['snapshot']
        parts=[c for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id']]
        self.assertEqual([(c['evidence']['start'],c['evidence']['end'],c['status']) for c in parts],[(0,2,'unassigned'),(2,5,'doctor_revised')])

    def test_medication_group_and_active_input_are_not_bypassed(self):
        from unicare_scribe.domain.medication import create_medication
        field=dict(field_key='plan.medications.name',value={'kind':'text','text':'合成药名'},
            polarity='affirmed',certainty='stated',temporal_context='planned')
        s=create_medication(self.snapshot,dict(request_id=str(uuid4()),base_revision=self.snapshot['revision'],fields=[field]),actor_id=self.actor)['snapshot']
        target=next(f for f in s['facts'] if f['field_key']=='plan.medications.name')
        request={**self.request,'base_revision':s['revision'],'fact_id':target['fact_id']}
        with self.assertRaisesRegex(ContractError,'source_revision_target_unsupported'):revise_source(s,request,actor_id=self.actor)
        with self.assertRaisesRegex(ContractError,'input_active'):revise_source(self.snapshot,self.request,actor_id=self.actor,active_input=True)

    def test_excluded_source_cannot_be_reused_as_correction(self):
        from unicare_scribe.domain.review import exclude_source
        s=exclude_source(self.snapshot,dict(request_id=str(uuid4()),base_revision=self.snapshot['revision'],
            evidence=self.request['evidence'],reason='合成测试排除'),actor_id=self.actor)['snapshot']
        with self.assertRaisesRegex(ContractError,'source_span_changed'):
            revise_source(s,{**self.request,'base_revision':s['revision']},actor_id=self.actor)
