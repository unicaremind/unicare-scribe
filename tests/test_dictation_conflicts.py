"""Repeated fields and spoken corrections must remain recoverable, not silently replace facts."""
import copy
import json
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.append import append_source


class TestDictationConflicts(TestCase):
    def setUp(self):
        self.base=json.loads((Path(__file__).resolve().parents[1]/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']

    def source(self,text):
        source=copy.deepcopy(self.base['sources'][0]);source['source_id']=str(uuid4())
        source['segments']=[{'segment_id':'s1','text':text}]
        return source

    def candidate(self,source,quote,field,cid):
        start=source['segments'][0]['text'].index(quote)
        return dict(candidate_id=cid,field_key=field,candidate_item_key=None,value={'kind':'text','text':quote},
            polarity='affirmed',certainty='stated',temporal_context='unspecified',evidence=[dict(
                draft_id=self.base['draft_id'],source_id=source['source_id'],source_revision=source['source_revision'],
                segment_id='s1',start=start,end=start+len(quote))])

    def initial(self,source,candidates):
        s=self.base
        return process_initial(s['draft_id'],1,s['release_bundle_id'],s['visit_type'],s['expires_at'],[source],
            {'base_revision':1,'candidates':candidates})

    def test_nonadjacent_same_field_keeps_second_span_unassigned(self):
        source=self.source('既往甲病。现在咳嗽。既往乙病。')
        result=self.initial(source,[self.candidate(source,'既往甲病','past_history','a'),
            self.candidate(source,'既往乙病','past_history','b')])
        self.assertEqual([f['value']['text'] for f in result['snapshot']['facts']],['既往甲病'])
        self.assertEqual(result['rejected'],[{'candidate_id':'b','code':'duplicate_fact_slot'}])
        second=source['segments'][0]['text'].index('既往乙病')
        self.assertTrue(any(c['status']=='unassigned' and c['evidence']['start']<=second<c['evidence']['end']
            for c in result['snapshot']['source_coverage']))
        self.assertEqual(result['snapshot']['sources'],[source])

    def test_spoken_correction_does_not_automatically_overwrite_first_value(self):
        source=self.source('咳嗽三天，不对，五天')
        result=self.initial(source,[self.candidate(source,'咳嗽三天','chief_complaint','a'),
            self.candidate(source,'五天','chief_complaint','b')])
        self.assertEqual(result['snapshot']['facts'][0]['value']['text'],'咳嗽三天')
        self.assertEqual(result['rejected'][0]['code'],'duplicate_fact_slot')
        self.assertTrue(any(c['status']=='unassigned' for c in result['snapshot']['source_coverage']))
        self.assertTrue(all(f['review_status']=='pending' for f in result['snapshot']['facts']))

    def test_later_correction_preserves_existing_fact_and_new_source(self):
        source=self.source('咳嗽三天')
        initial=self.initial(source,[self.candidate(source,'咳嗽三天','chief_complaint','a')])['snapshot']
        before=copy.deepcopy(initial);later=self.source('更正为五天')
        result=append_source(initial,later,{'base_revision':initial['revision'],
            'candidates':[self.candidate(later,'更正为五天','chief_complaint','b')]})
        self.assertEqual(result['held'],1);self.assertEqual(result['added'],0)
        self.assertEqual(result['snapshot']['facts'],before['facts'])
        self.assertEqual(result['snapshot']['sources'],[source,later])
        self.assertTrue(all(c['status']=='unassigned' for c in result['snapshot']['source_coverage']
            if c['evidence']['source_id']==later['source_id']))
        self.assertEqual(initial,before)
