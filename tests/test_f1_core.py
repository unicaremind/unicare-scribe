import copy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
import _bootstrap
from unicare_scribe.contracts import ContractError, parse
from unicare_scribe.domain.facts import accept_candidates, FactError
from unicare_scribe.domain.processing import process_initial
from unicare_scribe.domain.editing import apply_edits
from unicare_scribe.rendering import render, prepare_output, text_hash
from unicare_scribe.qc.f1 import run_qc, mechanical_checks_passed, REQUIRED_RULES

ROOT = Path(__file__).resolve().parents[1]


class TestF1Core(TestCase):
    def setUp(self):
        example = json.loads((ROOT/'contracts/v1/examples/01-normal.json').read_text())
        self.snapshot = example['bundles'][0]['snapshot']
        self.candidates = []
        for n,f in enumerate(self.snapshot['facts']):
            c = {k:copy.deepcopy(f[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            c.update(candidate_id=str(n),candidate_item_key='diagnosis1' if f['item_id'] else None)
            self.candidates.append(c)

    def process(self, candidates=None):
        s=self.snapshot
        return process_initial(s['draft_id'],s['revision'],s['release_bundle_id'],s['visit_type'],s['expires_at'],s['sources'],
                               {'base_revision':s['revision'],'candidates':self.candidates if candidates is None else candidates})

    def test_real_pipeline_preserves_uncertainty_and_requires_review(self):
        result=self.process()
        self.assertEqual(result['snapshot']['revision'],self.snapshot['revision']+1)
        self.assertIn('诊断：考虑上呼吸道感染',result['snapshot']['body'])
        self.assertEqual(result['qc']['status'],'completed')
        self.assertFalse(mechanical_checks_passed(result['qc']))
        self.assertTrue(all(f['review_status']=='pending' for f in result['snapshot']['facts']))
        self.assertEqual(len(result['fact_spans']),len(self.candidates))

    def test_omitted_final_sentence_is_visible_and_blocks(self):
        result=self.process(self.candidates[:-1])
        self.assertTrue(any(x['status']=='unassigned' for x in result['snapshot']['source_coverage']))
        self.assertTrue(any(f['severity']=='BLOCK' for f in result['qc']['findings']))

    def test_narrowed_quote_leaves_qualifier_unassigned(self):
        self.candidates[3]['value']['text']='上呼吸道感染'
        self.candidates[3]['evidence'][0]['start']=2
        result=self.process()
        self.assertTrue(any(c['status']=='unassigned' and c['evidence']['end']==2 for c in result['snapshot']['source_coverage']))
        self.assertFalse(mechanical_checks_passed(result['qc']))

    def test_cannot_drop_qualifier_from_full_quote(self):
        self.candidates[3]['value']['text']='上呼吸道感染'
        result=self.process()
        self.assertIn('non_verbatim_candidate',[r['code'] for r in result['rejected']])
        self.assertNotIn('诊断：',result['snapshot']['body'])

    def test_cross_draft_and_stale_batch_rejected(self):
        self.candidates[0]['evidence'][0]['draft_id']=str(uuid4())
        result=self.process()
        self.assertIn('cross_draft_evidence',[r['code'] for r in result['rejected']])
        with self.assertRaisesRegex(FactError,'stale_revision'):
            accept_candidates(self.snapshot['draft_id'],3,self.snapshot['sources'],{'base_revision':2,'candidates':[]})

    def test_unvalidated_quantity_not_silently_normalized(self):
        self.candidates[0]['value']={'kind':'quantity','decimal':'3','unit':'day'}
        result=self.process()
        self.assertIn('normalization_not_supported',[r['code'] for r in result['rejected']])

    def test_no_accepted_facts_keeps_raw_coverage(self):
        result=self.process([])
        self.assertEqual(result['snapshot']['body'],'')
        self.assertFalse(mechanical_checks_passed(result['qc']))
        self.assertTrue(result['snapshot']['source_coverage'])
        self.assertEqual(result['state'],'REVIEW_REQUIRED')

    def test_forged_source_and_unknown_properties_fail_schema(self):
        self.candidates[0]['source']='doctor_edited'
        with self.assertRaisesRegex(ContractError,'invalid_contract'):self.process()

    def test_body_has_no_unspoken_defaults(self):
        body=self.process()['snapshot']['body']
        for phrase in ('无特殊','无过敏','未见异常','精神饮食可'):
            self.assertNotIn(phrase,body)

    def test_rule_exception_fails_closed_without_clinical_error_text(self):
        snapshot=self.process()['snapshot']
        with patch('unicare_scribe.qc.f1._source',side_effect=RuntimeError('clinical secret')):
            # Registry holds immutable function references; simulate a failing registered rule.
            with patch.dict('unicare_scribe.qc.f1._RULES',{'f1.source@1':lambda _: (_ for _ in ()).throw(RuntimeError('clinical secret'))}):
                result=run_qc(snapshot)
        self.assertEqual(result['status'],'failed')
        self.assertNotIn('clinical secret',str(result))
        self.assertFalse(mechanical_checks_passed(result))

    def test_rule_registry_missing_cannot_look_completed(self):
        with patch.dict('unicare_scribe.qc.f1._RULES',{},clear=True):
            result=run_qc(self.process()['snapshot'])
        self.assertEqual(result['status'],'failed');self.assertFalse(mechanical_checks_passed(result))

    def test_forged_body_is_blocked(self):
        snapshot=self.process()['snapshot'];snapshot['body']+='无过敏'
        snapshot['body_hash']=text_hash(snapshot['body'])
        self.assertFalse(mechanical_checks_passed(run_qc(snapshot)))

    def test_selected_output_hash_and_no_control_keys(self):
        snapshot=self.process()['snapshot']
        request=dict(request_id=str(uuid4()),revision=snapshot['revision'],device_id=str(uuid4()),field_keys=['chief_complaint','diagnosis.name'])
        p=prepare_output(snapshot,request,prepared_output_id=str(uuid4()),host_profile='test',host_profile_version='1',expires_at='2026-09-12T00:05:00Z')
        self.assertNotEqual(p['body_hash'],p['output_hash'])
        self.assertNotIn('\n',p['final_utf8'])
        self.assertEqual(p['byte_length'],len(p['final_utf8'].encode()))

    def test_medication_slots_cannot_be_rendered_without_drug_name(self):
        fact=copy.deepcopy(self.snapshot['facts'][0]);fact['field_key']='plan.medications.dose';fact['item_id']=str(uuid4())
        with self.assertRaisesRegex(FactError,'medication_name_missing'):render([fact])

    def test_doctor_correction_new_revision_no_mutation(self):
        snapshot=self.process()['snapshot'];before=copy.deepcopy(snapshot);f=snapshot['facts'][0]
        replacement={k:copy.deepcopy(f[k]) for k in ('field_key','item_id','value','polarity','certainty','temporal_context')}
        replacement['value']['text']='咳嗽五天'
        request=dict(request_id=str(uuid4()),base_revision=snapshot['revision'],edits=[dict(op='replace',fact_id=f['fact_id'],item_id=f['item_id'],replacement=replacement)])
        result=apply_edits(snapshot,request)
        self.assertEqual(snapshot,before)
        self.assertEqual(result['snapshot']['revision'],snapshot['revision']+1)
        self.assertIn('主诉：咳嗽五天',result['snapshot']['body'])
        self.assertEqual(result['snapshot']['expires_at'],snapshot['expires_at'])
        self.assertTrue(result['invalidate_confirmations'])
        self.assertEqual(result['snapshot']['facts'][1],snapshot['facts'][1])
        with self.assertRaisesRegex(FactError,'stale_revision'):apply_edits(result['snapshot'],request)
        with self.assertRaisesRegex(FactError,'input_active'):apply_edits(snapshot,request,active_input=True)
        request['edits'][0]['replacement']['field_key']='allergy'
        with self.assertRaisesRegex(FactError,'edit_identity_mismatch'):apply_edits(snapshot,request)

    def test_deleted_fact_cannot_receive_late_edit(self):
        snapshot=self.process()['snapshot'];f=snapshot['facts'][0]
        request=dict(request_id=str(uuid4()),base_revision=snapshot['revision'],edits=[dict(op='remove',fact_id=f['fact_id'],item_id=f['item_id'])])
        changed=apply_edits(snapshot,request)['snapshot'];request['base_revision']=changed['revision']
        with self.assertRaisesRegex(FactError,'unknown_fact'):apply_edits(changed,request)

    def test_qc_action_codes_and_failed_rules_do_not_leak_error_text(self):
        result = self.process(self.candidates[:-1])
        codes = {f.get('code') for f in result['qc']['findings']}
        self.assertTrue({'source_unassigned', 'facts_unreviewed'} <= codes)
        empty = self.process([])['qc']
        self.assertEqual(empty['status'], 'completed')
        self.assertIn('draft_empty', {f.get('code') for f in empty['findings']})
        self.assertFalse(mechanical_checks_passed(empty))
        with patch('unicare_scribe.qc.f1._RULES', {'f1.source@1': lambda s: (_ for _ in ()).throw(Exception('private clinical text'))}):
            failed = run_qc(result['snapshot'])
        self.assertEqual(failed['status'], 'failed')
        self.assertTrue(all(f['code'] == 'qc_rule_failed' for f in failed['findings']))
        self.assertNotIn('private clinical text', json.dumps(failed))
        self.assertFalse(mechanical_checks_passed(failed))
