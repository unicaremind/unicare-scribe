"""补录: appending a later dictation never changes what the doctor already has."""
import copy
import json
from pathlib import Path
from unittest import TestCase
from uuid import uuid4
import _bootstrap
from unicare_scribe.contracts import ContractError
from unicare_scribe.domain.append import append_source
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.review import review_facts, exclude_source
from unicare_scribe.rendering.policy import compile_policy
from unicare_scribe.template import resolve

ROOT=Path(__file__).resolve().parents[1]


class TestAppend(TestCase):
    def setUp(self):
        self.policy=compile_policy(resolve(ROOT/'templates/base/outpatient_note.western_medicine'))
        f=json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())['bundles'][0]['snapshot']
        self.draft=f['draft_id'];self.expires=f['expires_at']
        cands=[]
        for n,fact in enumerate(f['facts']):
            c={k:copy.deepcopy(fact[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            c.update(candidate_id=str(n),candidate_item_key='diagnosis' if fact['item_id'] else None);cands.append(c)
        s=process_initial(self.draft,1,'t@1','first',self.expires,f['sources'],dict(base_revision=1,candidates=cands),policy=self.policy)['snapshot']
        self.snapshot=review_facts(s,dict(request_id=str(uuid4()),base_revision=2,fact_ids=[x['fact_id'] for x in s['facts']]),
            actor_id=str(uuid4()),policy=self.policy)['snapshot']  # revision 3, all reviewed

    def source(self,*texts):
        return dict(source_id=str(uuid4()),source_revision=1,kind='audio',recording_id=str(uuid4()),
                    segments=[dict(segment_id='s%d'%(i+1),text=t) for i,t in enumerate(texts)],expires_at=self.expires)

    def cand(self,source,n,key,seg,text,group=None,polarity='affirmed'):
        return dict(candidate_id='a%d'%n,field_key=key,candidate_item_key=group,value=dict(kind='text',text=text),
            polarity=polarity,certainty='stated',temporal_context='current',
            evidence=[dict(draft_id=self.draft,source_id=source['source_id'],source_revision=1,segment_id=seg,start=0,end=len(text))])

    def test_new_facts_are_added_pending_and_existing_ones_untouched(self):
        src=self.source('青霉素过敏','另见肺炎','咳嗽五天')
        batch=dict(base_revision=3,candidates=[self.cand(src,1,'allergy','s1','青霉素过敏'),
            self.cand(src,2,'diagnosis.name','s2','另见肺炎',group='d2'),self.cand(src,3,'chief_complaint','s3','咳嗽五天')])
        before=copy.deepcopy(self.snapshot)
        r=append_source(self.snapshot,src,batch,policy=self.policy);s=r['snapshot']
        self.assertEqual(s['revision'],4);self.assertEqual((r['added'],r['held']),(2,1))
        self.assertEqual(self.snapshot,before)  # input not mutated
        old={f['fact_id']:f for f in before['facts']}
        for f in s['facts']:
            if f['fact_id'] in old:self.assertEqual(f,old[f['fact_id']])
        new=[f for f in s['facts'] if f['fact_id'] not in old]
        self.assertEqual(sorted(f['field_key'] for f in new),['allergy','diagnosis.name'])
        self.assertTrue(all(f['review_status']=='pending' and f['source']=='transcribed' for f in new))
        # the second chief complaint is held back as unassigned text, not merged or overwritten
        cc=[f for f in s['facts'] if f['field_key']=='chief_complaint'];self.assertEqual([f['value']['text'] for f in cc],['咳嗽三天'])
        held=[c for c in s['source_coverage'] if c['evidence']['source_id']==src['source_id'] and c['status']=='unassigned']
        self.assertEqual([c['evidence']['segment_id'] for c in held],['s3'])
        self.assertIn('青霉素过敏',s['body']);self.assertEqual(len(s['sources']),2)
        self.assertEqual(len([d for d in s['facts'] if d['field_key']=='diagnosis.name']),2)

    def test_rebase_onto_later_revision_and_doctor_exclusions_survive(self):
        src=self.source('补充：无药物过敏','旁人说话')
        # candidate batch computed against revision 3 is published after the doctor moved the draft on
        batch=dict(base_revision=3,candidates=[self.cand(src,1,'allergy','s1','补充：无药物过敏',polarity='denied')])
        r=append_source(self.snapshot,src,batch,policy=self.policy)
        later=r['snapshot']
        src2=self.source('查体：双肺呼吸音粗')
        r2=append_source(later,src2,dict(base_revision=1,candidates=[]),policy=self.policy)
        self.assertEqual(r2['snapshot']['revision'],5);self.assertEqual(r2['added'],0)
        self.assertTrue(any(c['status']=='unassigned' and c['evidence']['source_id']==src2['source_id'] for c in r2['snapshot']['source_coverage']))
        self.assertEqual(r2['snapshot']['facts'],later['facts'])
        self.assertEqual([f['state'] for f in later['field_states'] if f['field_key']=='allergy'],['explicitly_denied'])
        self.assertTrue(any(f.get('code')=='source_unassigned' for f in r2['qc']['findings']))  # doctor still has to classify it

    def test_rejections(self):
        src=self.source('咳嗽')
        for bad,code in ((dict(src,expires_at='2099-01-01T00:00:00Z'),'source_ttl_mismatch'),(dict(src,kind='paste'),None),
                         (copy.deepcopy(self.snapshot['sources'][0]),'duplicate_source')):
            with self.assertRaises(ContractError) as e:append_source(self.snapshot,bad,dict(base_revision=3,candidates=[]),policy=self.policy)
            if code:self.assertEqual(str(e.exception),code)
        # a non-verbatim candidate is rejected but the source text is still kept for the doctor
        r=append_source(self.snapshot,src,dict(base_revision=3,candidates=[dict(self.cand(src,1,'present_illness','s1','咳嗽'),value=dict(kind='text',text='咳嗽加重'))]),policy=self.policy)
        self.assertEqual(r['added'],0);self.assertEqual(r['rejected'],1)
        self.assertTrue(any(c['status']=='unassigned' and c['evidence']['source_id']==src['source_id'] for c in r['snapshot']['source_coverage']))
