"""Doctor-directed source classification preserves literal text and provenance."""
import copy
import json
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from unicare_scribe.contracts import ContractError
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.review import assign_source, exclude_source
from unicare_scribe.domain.review_events import reviewed_fact_ids
from unicare_scribe.qc.f1 import mechanical_checks_passed
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.template import resolve

ROOT=Path(__file__).resolve().parents[1]


class TestSourceAssignment(TestCase):
    def setUp(self):
        self.actor=str(uuid4())
        self.policy=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        self.fixture=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        f=self.fixture
        # Give present illness its own utterance; the baseline fixture shares s1 with chief complaint.
        f['sources'][0]['segments'].append(dict(segment_id='illness',text='咳嗽三天'))
        f['facts'][1]['evidence'][0]['segment_id']='illness'
        self.snapshot=process_initial(f['draft_id'],1,'manual-recovery@1',f['visit_type'],f['expires_at'],
            f['sources'],dict(base_revision=1,candidates=[]),policy=self.policy)['snapshot']

    def request(self,snapshot=None,index=0):
        s=snapshot or self.snapshot;fact=self.fixture['facts'][index]
        return dict(request_id=str(uuid4()),base_revision=s['revision'],evidence=copy.deepcopy(fact['evidence'][0]),
            **{k:fact[k] for k in ('field_key','polarity','certainty','temporal_context')})

    def apply(self,request,snapshot=None):
        return assign_source(snapshot or self.snapshot,request,actor_id=self.actor,policy=self.policy)

    def test_literal_source_assignment_covers_only_selected_span_and_records_review(self):
        original=copy.deepcopy(self.snapshot);req=self.request();result=self.apply(req);s=result['snapshot']
        fact=s['facts'][0]
        self.assertEqual(fact['value'],self.fixture['facts'][0]['value'])
        self.assertEqual(fact['evidence'],[req['evidence']])
        self.assertEqual(fact['source'],'transcribed')
        self.assertIn(fact['fact_id'],reviewed_fact_ids(s))
        self.assertEqual(s['review_events'][0]['actor_id'],self.actor)
        self.assertEqual(s['expires_at'],original['expires_at'])
        self.assertEqual(self.snapshot,original)
        self.assertTrue(any(c['status']=='unassigned' for c in s['source_coverage']))
        self.assertFalse(any(c['status']=='doctor_excluded' for c in s['source_coverage']))
        self.assertFalse(mechanical_checks_passed(result['qc'],policy=self.policy))

    def test_all_explicit_assignments_can_finish_without_excluding_clinical_source(self):
        s=self.snapshot;seen=set()
        for i,fact in enumerate(self.fixture['facts']):
            reference=json.dumps(fact['evidence'][0],sort_keys=True)
            if reference in seen:continue
            seen.add(reference)
            result=self.apply(self.request(s,i),s);s=result['snapshot']
        self.assertTrue(mechanical_checks_passed(result['qc'],policy=self.policy))
        self.assertTrue(all(c['status']=='extracted' for c in s['source_coverage']))
        self.assertEqual(len(s['facts']),len(seen))

    def test_stale_foreign_and_changed_range_rejected(self):
        for key,value in [('draft_id',str(uuid4())),('source_revision',99),('start',1)]:
            with self.subTest(key=key):
                req=self.request();req['evidence'][key]=value
                with self.assertRaises(ContractError):self.apply(req)
        req=self.request();req['base_revision']=1
        with self.assertRaises(ContractError):self.apply(req)

    def test_already_assigned_excluded_and_duplicate_slot_rejected(self):
        req=self.request();s=self.apply(req)['snapshot']
        req=self.request(s)
        with self.assertRaisesRegex(ContractError,'source_span_changed'):self.apply(req,s)
        req=self.request(s,2);req['field_key']=s['facts'][0]['field_key']
        with self.assertRaisesRegex(ContractError,'duplicate_fact_slot'):self.apply(req,s)
        req=self.request();s=exclude_source(self.snapshot,dict(request_id=str(uuid4()),base_revision=2,
            evidence=req['evidence'],reason='显式排除'),actor_id=self.actor,policy=self.policy)['snapshot']
        req['base_revision']=3
        with self.assertRaisesRegex(ContractError,'source_span_changed'):self.apply(req,s)

    def test_client_cannot_supply_text_actor_or_medication_attribute(self):
        for key,value in [('value',dict(kind='text',text='fabricated')),('actor_id',str(uuid4())),('item_id',str(uuid4()))]:
            req=self.request();req[key]=value
            with self.assertRaises(ContractError):self.apply(req)
        req=self.request();req['field_key']='plan.medications.dose'
        with self.assertRaises(ContractError):self.apply(req)

    def test_unicode_negation_retained_and_active_input_rejected(self):
        s=copy.deepcopy(self.snapshot);ref=self.request()['evidence'];quote='无发热😀'
        source=next(x for x in s['sources'] if x['source_id']==ref['source_id'])
        next(x for x in source['segments'] if x['segment_id']==ref['segment_id'])['text']=quote
        req=self.request();req['evidence']['end']=len(quote);req['polarity']='denied'
        result=self.apply(req,s)
        self.assertEqual(result['snapshot']['facts'][0]['value']['text'],quote)
        self.assertEqual(result['snapshot']['field_states'][0]['state'],'explicitly_denied')
        with self.assertRaisesRegex(ContractError,'input_active'):
            assign_source(s,req,actor_id=self.actor,policy=self.policy,active_input=True)
