import copy
from uuid import uuid4
from unittest import TestCase
import _bootstrap
import test_revise_source as _revise_tests
from unicare_scribe.contracts import ContractError,parse
from unicare_scribe.domain.review import revise_source,undo_source_revision,review_facts,exclude_source
from unicare_scribe.domain.editing import apply_edits
from unicare_scribe.domain.review_events import reviewed_fact_ids,validate_events


class TestUndoSourceRevision(TestCase):
    def setUp(self):
        fixture=_revise_tests.TestReviseSource();fixture.setUp()
        self.actor=fixture.actor;self.before=fixture.snapshot;self.revise=fixture.request
        self.revised=revise_source(self.before,self.revise,actor_id=self.actor)['snapshot']
        self.undo=dict(request_id=str(uuid4()),base_revision=self.revised['revision'],revise_request_id=self.revise['request_id'])

    def restore(self,snapshot=None,request=None,**kwargs):
        return undo_source_revision(snapshot or self.revised,request or self.undo,
            before=self.before,revised=self.revised,actor_id=self.actor,**kwargs)

    def test_restores_value_semantics_and_reopens_source_with_append_only_audit(self):
        original=copy.deepcopy(self.revised)
        result=self.restore();s=result['snapshot'];fid=self.revise['fact_id']
        old=next(f for f in self.before['facts'] if f['fact_id']==fid)
        restored=next(f for f in s['facts'] if f['fact_id']==fid)
        for key in ('fact_id','item_id','field_key','value','polarity','certainty','temporal_context','evidence'):
            self.assertEqual(restored[key],old[key])
        self.assertEqual(restored['edit_event_id'],self.undo['request_id'])
        self.assertEqual(restored['source'],'doctor_edited');self.assertEqual(restored['review_status'],'reviewed')
        self.assertEqual(s['review_events'][:-1],original['review_events'])
        self.assertEqual(s['review_events'][-1]['target_event_id'],self.revise['request_id'])
        self.assertEqual(s['review_events'][-1]['actor_id'],self.actor)
        coverage=next(c for c in s['source_coverage'] if c['evidence']==self.revise['evidence'])
        self.assertEqual(coverage['status'],'unassigned');self.assertNotIn('doctor_event_id',coverage)
        self.assertIn(fid,reviewed_fact_ids(s));self.assertTrue(result['invalidate_confirmations'])
        self.assertEqual(s['expires_at'],original['expires_at']);self.assertEqual(s['sources'],original['sources'])
        self.assertEqual(self.revised,original)
        self.assertTrue(any(f['severity']=='BLOCK' and f.get('code')=='source_unassigned' for f in result['qc']['findings']))

    def test_other_fact_edits_survive_and_review_only_on_target_is_allowed(self):
        fid=self.revise['fact_id'];other=next(f for f in self.revised['facts'] if f['fact_id']!=fid)
        replacement={k:copy.deepcopy(other[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement['value']={'kind':'text','text':'后续医生输入'}
        s=apply_edits(self.revised,dict(request_id=str(uuid4()),base_revision=self.revised['revision'],
            edits=[dict(op='replace',fact_id=other['fact_id'],item_id=other['item_id'],replacement=replacement)]),actor_id=self.actor)['snapshot']
        s=review_facts(s,dict(request_id=str(uuid4()),base_revision=s['revision'],fact_ids=[fid]),actor_id=self.actor)['snapshot']
        restored=self.restore(s,{**self.undo,'base_revision':s['revision']})['snapshot']
        self.assertEqual([f for f in restored['facts'] if f['fact_id']!=fid],[f for f in s['facts'] if f['fact_id']!=fid])
        self.assertEqual(restored['review_events'][:-1],s['review_events'])

    def test_target_later_edit_or_removal_blocks_restore(self):
        target=next(f for f in self.revised['facts'] if f['fact_id']==self.revise['fact_id'])
        for op in ('replace','remove'):
            patch=dict(op=op,fact_id=target['fact_id'],item_id=target['item_id'])
            if op=='replace':
                patch['replacement']={k:copy.deepcopy(target[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
                patch['replacement']['temporal_context']='historical'
            s=apply_edits(self.revised,dict(request_id=str(uuid4()),base_revision=self.revised['revision'],edits=[patch]),actor_id=self.actor)['snapshot']
            with self.subTest(op=op),self.assertRaisesRegex(ContractError,'undo_target_changed'):
                self.restore(s,{**self.undo,'base_revision':s['revision']})

    def test_changed_original_or_correction_source_blocks_restore(self):
        target=next(f for f in self.before['facts'] if f['fact_id']==self.revise['fact_id'])
        for ref in [*target['evidence'],self.revise['evidence']]:
            s=copy.deepcopy(self.revised)
            source=next(x for x in s['sources'] if x['source_id']==ref['source_id'])
            segment=next(x for x in source['segments'] if x['segment_id']==ref['segment_id'])
            segment['text']='变'*len(segment['text'])
            with self.assertRaisesRegex(ContractError,'undo_source_changed'):self.restore(s)

    def test_duplicate_undo_rejected_and_reopened_span_can_be_handled_again(self):
        s=self.restore()['snapshot']
        with self.assertRaisesRegex(ContractError,'undo_already_applied'):
            self.restore(s,{**self.undo,'request_id':str(uuid4()),'base_revision':s['revision']})
        again={**self.revise,'request_id':str(uuid4()),'base_revision':s['revision']}
        next_revision=revise_source(s,again,actor_id=self.actor)['snapshot']
        span=next(c for c in next_revision['source_coverage'] if c['evidence']==self.revise['evidence'])
        self.assertEqual(span['status'],'doctor_revised');self.assertEqual(span['doctor_event_id'],again['request_id'])
        excluded=exclude_source(s,dict(request_id=str(uuid4()),base_revision=s['revision'],
            evidence=self.revise['evidence'],reason='医生明确排除'),actor_id=self.actor)['snapshot']
        self.assertEqual(next(c for c in excluded['source_coverage'] if c['evidence']==self.revise['evidence'])['status'],'doctor_excluded')

    def test_revision_identity_and_untrusted_restore_payload_rejected(self):
        for delta in ({'base_revision':999},{'revise_request_id':str(uuid4())},{'fact_id':self.revise['fact_id']},
                      {'before':self.before},{'actor_id':self.actor}):
            with self.subTest(delta=list(delta)),self.assertRaises(ContractError):self.restore(request={**self.undo,**delta})
        before=copy.deepcopy(self.before);before['draft_id']=str(uuid4())
        with self.assertRaisesRegex(ContractError,'undo_binding_mismatch'):
            undo_source_revision(self.revised,self.undo,before=before,revised=self.revised,actor_id=self.actor)
        with self.assertRaisesRegex(ContractError,'input_active'):self.restore(active_input=True)

    def test_invalid_or_duplicate_undo_links_cannot_dispose_source(self):
        s=self.restore()['snapshot'];valid=s['review_events'][-1]
        for target in (str(uuid4()),valid['event_id']):
            malformed=copy.deepcopy(s);malformed['review_events'][-1]['target_event_id']=target
            with self.assertRaisesRegex(ContractError,'invalid_source_revision_undo'):validate_events(malformed)
        malformed=copy.deepcopy(s);malformed['review_events'][-1]['fact_reviews'][0]['fact_id']=str(uuid4())
        with self.assertRaisesRegex(ContractError,'invalid_source_revision_undo'):validate_events(malformed)
        duplicate={**valid,'event_id':str(uuid4()),'revision':s['revision']+1}
        malformed=copy.deepcopy(s);malformed['revision']+=1;malformed['review_events'].append(duplicate)
        with self.assertRaisesRegex(ContractError,'duplicate_source_revision_undo'):validate_events(malformed)
        wrong=copy.deepcopy(self.revised['review_events'][-1]);wrong['target_event_id']=valid['target_event_id']
        with self.assertRaises(ContractError):parse('facts','ReviewEvent',wrong)
