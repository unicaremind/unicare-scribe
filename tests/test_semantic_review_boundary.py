"""Review safety regressions, not an oracle for clinical correctness.

Stronger future validators may reject these inputs. If accepted, they must never
become reviewed merely because their quoted text exists in the frozen source.
"""
import copy
import json
from pathlib import Path
from unittest import TestCase
import _bootstrap
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.qc.f1 import mechanical_checks_passed


class TestSemanticReviewBoundary(TestCase):
    def process(self,text,definitions):
        example=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())
        original=example['bundles'][0]['snapshot']
        source=copy.deepcopy(original['sources'][0])
        source['segments']=[{'segment_id':'s1','text':text}]
        candidates=[]
        for n,(field,quote,group,semantics) in enumerate(definitions):
            start=text.index(quote)
            candidates.append(dict(candidate_id=str(n),field_key=field,candidate_item_key=group,
                value={'kind':'text','text':quote},polarity=semantics.get('polarity','affirmed'),
                certainty=semantics.get('certainty','stated'),temporal_context=semantics.get('temporal_context','current'),
                evidence=[dict(draft_id=original['draft_id'],source_id=source['source_id'],source_revision=source['source_revision'],
                    segment_id='s1',start=start,end=start+len(quote))]))
        return process_initial(original['draft_id'],original['revision'],original['release_bundle_id'],original['visit_type'],
            original['expires_at'],[source],{'base_revision':original['revision'],'candidates':candidates})

    def assert_requires_review(self,result):
        facts=result['snapshot']['facts']
        self.assertTrue(facts or result['rejected'])
        self.assertTrue(all(f['review_status']=='pending' for f in facts))
        self.assertFalse(mechanical_checks_passed(result['qc']))
        if facts:
            self.assertTrue(any(f.get('code')=='facts_unreviewed' for f in result['qc']['findings']))

    def test_swapped_medication_doses_cannot_become_automatically_reviewed(self):
        result=self.process('药甲1片；药乙2片',[
            ('plan.medications.name','药甲','a',{}),('plan.medications.dose','2片','a',{}),
            ('plan.medications.name','药乙','b',{}),('plan.medications.dose','1片','b',{})])
        self.assert_requires_review(result)

    def test_historical_statement_with_current_tag_requires_review(self):
        self.assert_requires_review(self.process('既往咳嗽',[
            ('past_history','既往咳嗽',None,{'temporal_context':'current'})]))

    def test_suspected_statement_with_stated_tag_requires_review(self):
        self.assert_requires_review(self.process('考虑甲病',[
            ('diagnosis.name','考虑甲病','d',{'certainty':'stated'})]))

    def test_denial_with_affirmed_tag_requires_review(self):
        self.assert_requires_review(self.process('否认胸痛',[
            ('present_illness','否认胸痛',None,{'polarity':'affirmed'})]))

class TestReviewFingerprint(TestCase):
    def test_semantic_changes_alone_invalidate_existing_review(self):
        from uuid import uuid4
        from unicare_scribe.domain.review_events import append_fact_event, reviewed_fact_ids
        snapshot=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        snapshot['review_events']=[]
        fact=snapshot['facts'][0];fact['review_status']='reviewed'
        append_fact_event(snapshot,str(uuid4()),str(uuid4()),'review_facts',[fact])
        self.assertIn(fact['fact_id'],reviewed_fact_ids(snapshot))
        for field,values in {'polarity':('affirmed','denied'),'certainty':('stated','suspected'),
                             'temporal_context':('current','historical')}.items():
            with self.subTest(field=field):
                altered=copy.deepcopy(snapshot)
                altered['facts'][0][field]=next(v for v in values if v!=fact[field])
                self.assertNotIn(fact['fact_id'],reviewed_fact_ids(altered))
