"""Explicit manual composition preserves each source span, including gaps between them."""
import copy
import json
from pathlib import Path
from uuid import uuid4
from unittest import TestCase
import _bootstrap
from unicare_scribe.contracts import ContractError,parse
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.review import revise_source,undo_source_revision
from unicare_scribe.domain.append import append_source
from unicare_scribe.domain.editing import apply_edits
from unicare_scribe.domain.review_events import reviewed_fact_ids


def fixture(policy=None,*,draft_id=None,expires_at=None):
    base=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
    ident=draft_id or base['draft_id'];expiry=expires_at or base['expires_at']
    for source in base['sources']:source['expires_at']=expiry
    source=copy.deepcopy(base['sources'][0]);source['source_id']=str(uuid4())
    source['segments']=[dict(segment_id='history',text='既往甲病。既往乙病。目前吸烟。既往丙病。')]
    candidates=[]
    for n,fact in enumerate(base['facts']):
        candidate={k:copy.deepcopy(fact[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
        for ref in candidate['evidence']:ref['draft_id']=ident
        candidate.update(candidate_id='base-'+str(n),candidate_item_key='diagnosis' if fact['item_id'] else None)
        candidates.append(candidate)
    text=source['segments'][0]['text']
    for n,(quote,field,temporal) in enumerate([('既往甲病。','past_history','historical'),('既往乙病。','past_history','historical'),
                                            ('目前吸烟。','smoking_history','current'),('既往丙病。','past_history','historical')]):
        at=text.index(quote)
        candidates.append(dict(candidate_id='new-'+str(n),candidate_item_key=None,field_key=field,
            value=dict(kind='text',text=quote),polarity='affirmed',certainty='stated',temporal_context=temporal,
            evidence=[dict(draft_id=ident,source_id=source['source_id'],source_revision=source['source_revision'],
                           segment_id='history',start=at,end=at+len(quote))]))
    result=process_initial(ident,1,base['release_bundle_id'],base['visit_type'],expiry,[*base['sources'],source],
        dict(base_revision=1,candidates=candidates),policy=policy)
    s=result['snapshot'];fact=next(f for f in s['facts'] if f['field_key']=='past_history')
    refs=[c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'] and c['status']=='unassigned']
    request=dict(request_id=str(uuid4()),base_revision=s['revision'],fact_id=fact['fact_id'],evidences=refs,
        value=dict(kind='text',text='既往甲病；既往乙病；既往丙病'),polarity='affirmed',certainty='stated',temporal_context='historical')
    return result,request


class TestMultiSourceRevision(TestCase):
    def setUp(self):
        result,self.request=fixture();self.before=result['snapshot'];self.actor=str(uuid4())

    def test_nonadjacent_history_fragments_compose_once_without_claiming_intervening_fact(self):
        self.assertEqual(len(self.request['evidences']),2)
        result=revise_source(self.before,self.request,actor_id=self.actor);s=result['snapshot']
        self.assertEqual(s['revision'],self.before['revision']+1)
        target=next(f for f in s['facts'] if f['fact_id']==self.request['fact_id'])
        old=next(f for f in self.before['facts'] if f['fact_id']==target['fact_id'])
        self.assertEqual(target['value'],self.request['value']);self.assertEqual(target['evidence'],old['evidence'])
        self.assertEqual(s['review_events'][-1]['evidences'],self.request['evidences']);self.assertNotIn('evidence',s['review_events'][-1])
        self.assertIn(target['fact_id'],reviewed_fact_ids(s))
        for ref in self.request['evidences']:
            entry=next(c for c in s['source_coverage'] if c['evidence']==ref)
            self.assertEqual(entry['status'],'doctor_revised');self.assertEqual(entry['doctor_event_id'],self.request['request_id'])
            self.assertEqual(entry['fact_ids'],[target['fact_id']])
        others=[f for f in s['facts'] if f['fact_id']!=target['fact_id']]
        self.assertEqual(others,[f for f in self.before['facts'] if f['fact_id']!=target['fact_id']])
        smoking=next(f for f in others if f['field_key']=='smoking_history')
        self.assertEqual(next(c for c in s['source_coverage'] if c['evidence']==smoking['evidence'][0])['status'],'extracted')
        self.assertEqual(s['sources'],self.before['sources'])

    def test_empty_duplicate_dual_shape_and_partial_ranges_rejected_without_mutation(self):
        original=copy.deepcopy(self.before)
        for refs in ([],[self.request['evidences'][0]]*2,[{**self.request['evidences'][0],'start':1},self.request['evidences'][1]]):
            with self.subTest(refs=refs),self.assertRaises(ContractError):
                revise_source(self.before,{**self.request,'evidences':refs},actor_id=self.actor)
        with self.assertRaises(ContractError):
            revise_source(self.before,{**self.request,'evidence':self.request['evidences'][0]},actor_id=self.actor)
        with self.assertRaises(ContractError):
            parse('requests','ReviseSource',{k:v for k,v in self.request.items() if k!='evidences'})
        self.assertEqual(self.before,original)

    def test_one_consumed_or_foreign_span_blocks_whole_revision(self):
        old=next(f for f in self.before['facts'] if f['fact_id']==self.request['fact_id'])
        for last in (old['evidence'][0],{**self.request['evidences'][1],'draft_id':str(uuid4())},
                     {**self.request['evidences'][1],'source_revision':999}):
            original=copy.deepcopy(self.before)
            with self.assertRaises(ContractError):
                revise_source(self.before,{**self.request,'evidences':[self.request['evidences'][0],last]},actor_id=self.actor)
            self.assertEqual(self.before,original)

    def test_sources_from_separate_recordings_keep_individual_identity_and_unselected_span(self):
        source=copy.deepcopy(self.before['sources'][0]);source['source_id']=str(uuid4());source['segments']=[dict(segment_id='later',text='另有丁病')]
        s=append_source(self.before,source,dict(base_revision=self.before['revision'],candidates=[]))['snapshot']
        later=next(c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id'])
        request={**self.request,'base_revision':s['revision'],'evidences':[self.request['evidences'][0],later]}
        s=revise_source(s,request,actor_id=self.actor)['snapshot']
        self.assertEqual(s['review_events'][-1]['evidences'],request['evidences'])
        unused=self.request['evidences'][1]
        self.assertEqual(next(c for c in s['source_coverage'] if c['evidence']==unused)['status'],'unassigned')

    def test_sixteen_spans_allowed_and_seventeenth_rejected(self):
        source=copy.deepcopy(self.before['sources'][0]);source['source_id']=str(uuid4())
        source['segments']=[dict(segment_id=str(i),text='片段'+str(i)) for i in range(17)]
        s=append_source(self.before,source,dict(base_revision=self.before['revision'],candidates=[]))['snapshot']
        refs=[c['evidence'] for c in s['source_coverage'] if c['evidence']['source_id']==source['source_id']]
        request={**self.request,'base_revision':s['revision'],'evidences':refs}
        with self.assertRaises(ContractError):revise_source(s,request,actor_id=self.actor)
        result=revise_source(s,{**request,'evidences':refs[:16]},actor_id=self.actor)['snapshot']
        self.assertEqual(len(result['review_events'][-1]['evidences']),16)
        self.assertEqual(next(c for c in result['source_coverage'] if c['evidence']==refs[16])['status'],'unassigned')

    def test_undo_reopens_all_selected_spans_and_preserves_the_gap(self):
        s=revise_source(self.before,self.request,actor_id=self.actor)['snapshot']
        undo=dict(request_id=str(uuid4()),base_revision=s['revision'],revise_request_id=self.request['request_id'])
        restored=undo_source_revision(s,undo,before=self.before,revised=s,actor_id=self.actor)['snapshot']
        for ref in self.request['evidences']:
            self.assertEqual(next(c for c in restored['source_coverage'] if c['evidence']==ref)['status'],'unassigned')
        for key in ('value','polarity','certainty','temporal_context','evidence'):
            fid=self.request['fact_id']
            self.assertEqual(next(f for f in restored['facts'] if f['fact_id']==fid)[key],next(f for f in self.before['facts'] if f['fact_id']==fid)[key])
        smoking=next(f for f in restored['facts'] if f['field_key']=='smoking_history')
        self.assertEqual(next(c for c in restored['source_coverage'] if c['evidence']==smoking['evidence'][0])['status'],'extracted')

    def test_any_selected_source_change_blocks_entire_undo(self):
        revised=revise_source(self.before,self.request,actor_id=self.actor)['snapshot']
        for ref in self.request['evidences']:
            current=copy.deepcopy(revised)
            source=next(x for x in current['sources'] if x['source_id']==ref['source_id'])
            segment=source['segments'][0];text=segment['text']
            segment['text']=text[:ref['start']]+'变'*(ref['end']-ref['start'])+text[ref['end']:]
            with self.assertRaisesRegex(ContractError,'undo_source_changed'):
                undo_source_revision(current,dict(request_id=str(uuid4()),base_revision=current['revision'],
                    revise_request_id=self.request['request_id']),before=self.before,revised=revised,actor_id=self.actor)

    def test_deletion_reopens_all_spans_and_event_shapes_remain_exclusive(self):
        revised=revise_source(self.before,self.request,actor_id=self.actor)['snapshot']
        target=next(f for f in revised['facts'] if f['fact_id']==self.request['fact_id'])
        result=apply_edits(revised,dict(request_id=str(uuid4()),base_revision=revised['revision'],
            edits=[dict(op='remove',fact_id=target['fact_id'],item_id=target['item_id'])]),actor_id=self.actor)['snapshot']
        for ref in self.request['evidences']:
            self.assertTrue(any(c['status']=='unassigned' and c['evidence']['source_id']==ref['source_id']
                and c['evidence']['segment_id']==ref['segment_id'] and c['evidence']['start']<=ref['start']
                and c['evidence']['end']>=ref['end'] for c in result['source_coverage']))
        event=copy.deepcopy(revised['review_events'][-1]);event['evidence']=event['evidences'][0]
        with self.assertRaises(ContractError):parse('facts','ReviewEvent',event)
        event.pop('evidence');event['kind']='edit_facts'
        with self.assertRaises(ContractError):parse('facts','ReviewEvent',event)
