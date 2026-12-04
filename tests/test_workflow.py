from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _bootstrap
from unicare_scribe.models import DocumentDraft, Segment, Source
from unicare_scribe.evidence import Patch, check_patch, normalize
from unicare_scribe.composer_guard import scan_body
from unicare_scribe.template import resolve, apply_overlay
from unicare_scribe.errors import TemplateResolutionError
from unicare_scribe.storage import Store, Conflict, NotFound
from unicare_scribe.workflow import Workflow, Blocked
from unicare_scribe.providers import Extractor, ProviderError
from unicare_scribe.qc import QCContext, run_qc
from helpers import draft, f

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'templates/base/outpatient_note.western_medicine'
OWNER = ('hospital-a', 'doctor-a')
SPOKEN = '主诉：咳嗽三天。现病史：咳嗽三天，伴黄痰。查体：双肺呼吸音粗。诊断：急性支气管炎。处置：一周后复诊。'


class Hardening(unittest.TestCase):
    def test_digit_sequences(self):
        self.assertEqual(normalize('一二零'), '120')
        self.assertEqual(normalize('二〇二六'), '2026')
        self.assertEqual(normalize('零点零五'), '0.05')

    def test_evidence_unknown_and_latin_and_negation(self):
        d = draft('无药物过敏史')
        for value in ('XYZ', '有药物过敏史'):
            self.assertTrue(check_patch(Patch('past_history', value, Source.TRANSCRIBED, ('s01',)), d))
        self.assertTrue(check_patch(Patch('unknown', '无药物过敏史', Source.TRANSCRIBED, ('s01',)), d,
                                    allowed_sources=resolve(BASE).source_policy('unknown')))

    def test_literal_mode_rejects_unit_change(self):
        self.assertTrue(check_patch(Patch('chief_complaint', '咳嗽3周', Source.TRANSCRIBED, ('s01',)),
                                    draft('咳嗽三天'), literal=True))

    def test_literal_mode_preserves_negation(self):
        for value in ('发热', '有发热'):
            self.assertTrue(check_patch(Patch('present_illness', value, Source.TRANSCRIBED, ('s01',)),
                                        draft('没有发热'), literal=True))
        self.assertFalse(check_patch(Patch('present_illness', '没有发热', Source.TRANSCRIBED, ('s01',)),
                                     draft('没有发热'), literal=True))

    def test_guard_drug_and_units_and_old_plan(self):
        d = draft('咳嗽三天')
        d.draft_state['chief_complaint'] = f('咳嗽3天', evidence=['s01'])
        self.assertTrue(scan_body('咳嗽3周', d))
        self.assertTrue(scan_body('阿莫西林口服', d))
        d.previous_plan = {'text': '10mg'}
        self.assertTrue(scan_body('10mg', d))

    def test_qc_uses_draft_body(self):
        d = draft('咳嗽三天')
        d.body_text = '体温39度'
        self.assertIn('fabrication', [f.rule_id for f in run_qc(QCContext(d))])

    def test_overlay_final_constraints(self):
        for ops in ([{'op': 'remove_field', 'field': 'visit_type'}],
                    [{'op': 'remove_field', 'field': 'temperature'},
                     {'op': 'add_field', 'field': 'temperature', 'spec': {'type': 'object'}}],
                    [{'op': 'set_required', 'field': 'past_history', 'value': 'false'}]):
            with self.assertRaises(TemplateResolutionError):
                apply_overlay(resolve(BASE), {'id': 'bad', 'ops': ops})


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'drafts.sqlite3')
        self.flow = Workflow(self.store, ROOT)
        self.counter = 0
        self.record = self.flow.create(OWNER, {'case_label': '第3位', 'department': '内科', 'doctor_name': '测试医生'}, 'create')

    def tearDown(self):
        self.tmp.cleanup()

    def mutate(self, action, **payload):
        self.counter += 1
        self.record = self.flow.mutate(OWNER, self.record['draft_id'], {'revision': self.record['revision'], **payload}, str(self.counter), action)
        return self.record

    def ready(self):
        return self.mutate('extract', text=SPOKEN)

    def test_end_to_end_and_reopen_invalidates_confirmation(self):
        self.ready()
        self.assertFalse(self.record['rejected'], self.record['rejected'])
        self.assertFalse([f for f in self.record['findings'] if f['severity'] == 'blocking'], self.record['findings'])
        self.assertNotIn('无特殊', self.record['body_text'])
        self.mutate('confirm', reviewed=True)
        version = self.record['revision']
        result = self.flow.export(OWNER, self.record['draft_id'], version)
        self.assertIn('咳嗽三天', result['body_text'])
        self.mutate('edit', fields={'chief_complaint': '咳嗽四天'})
        self.assertEqual(self.record['state'], 'review')
        with self.assertRaises(Conflict):
            self.flow.export(OWNER, self.record['draft_id'], version)
        self.mutate('confirm', reviewed=True)
        self.assertIn('咳嗽四天', self.flow.export(OWNER, self.record['draft_id'], self.record['revision'])['body_text'])

    def test_missing_diagnosis_blocks_until_doctor_supplies_it(self):
        self.mutate('extract', text='主诉：咳嗽三天。现病史：咳嗽三天。查体：咽红。处置：复诊。')
        with self.assertRaises(Blocked):
            self.mutate('confirm', reviewed=True)
        self.mutate('edit', fields={'diagnosis': {'primary': '医生填写的诊断', 'others': []}})
        self.mutate('confirm', reviewed=True)
        self.assertEqual(self.record['state'], 'confirmed')

    def test_provider_cannot_forge_source_system_field_unknown_or_type(self):
        patches = [
            {'field': 'chief_complaint', 'value': '虚构', 'source': 'doctor_edited'},
            {'field': 'unknown', 'value': '咳嗽三天', 'evidence': ['s01']},
            {'field': 'diagnosis', 'value': '咳嗽三天', 'evidence': ['s01']},
            {'field': 'medications', 'value': [{'name_as_spoken': '咳嗽', 'name_normalized': '虚构'}], 'evidence': ['s01']},
        ]
        with patch.object(self.flow.extractor, 'extract', return_value=patches):
            self.mutate('extract', text='咳嗽三天')
        self.assertEqual(len(self.record['rejected']), 4)
        self.assertNotIn('chief_complaint', self.record['fields'])

    def test_doctor_edits_survive_reextraction(self):
        self.ready()
        self.mutate('edit', fields={'chief_complaint': '咳嗽四天'})
        self.mutate('extract', text='主诉：咳嗽五天。')
        self.assertEqual(self.record['fields']['chief_complaint']['value'], '咳嗽四天')
        self.assertEqual(self.record['rejected'][0]['field'], 'chief_complaint')

    def test_stale_write_and_duplicate_request(self):
        payload = {'revision': 1, 'text': SPOKEN}
        first = self.flow.mutate(OWNER, self.record['draft_id'], payload, 'retry', 'extract')
        replay = self.flow.mutate(OWNER, self.record['draft_id'], payload, 'retry', 'extract')
        self.assertEqual(first, replay)
        self.assertEqual(len(replay['segments']), 1)
        with self.assertRaises(Conflict):
            self.flow.mutate(OWNER, self.record['draft_id'], payload, 'new', 'extract')
        with self.assertRaises(Conflict):
            self.flow.mutate(OWNER, self.record['draft_id'], {'revision': 2, 'text': '不同内容'}, 'retry', 'extract')

    def test_delayed_provider_result_does_not_overwrite_edit(self):
        def racing(*args):
            self.flow.mutate(OWNER, self.record['draft_id'], {'revision': 1, 'fields': {'chief_complaint': '医生修改'}}, 'race', 'edit')
            return []
        with patch.object(self.flow.extractor, 'extract', side_effect=racing):
            with self.assertRaises(Conflict):
                self.mutate('extract', text=SPOKEN)
        self.assertEqual(self.store.get(OWNER, self.record['draft_id'])['fields']['chief_complaint']['value'], '医生修改')

    def test_provider_failure_preserves_previous_draft(self):
        self.ready()
        before = self.store.get(OWNER, self.record['draft_id'])
        with patch.object(self.flow.extractor, 'extract', side_effect=ProviderError('offline')):
            with self.assertRaises(ProviderError):
                self.mutate('extract', text='补录')
        self.assertEqual(self.store.get(OWNER, self.record['draft_id']), before)

    def test_other_doctor_and_tenant_cannot_read(self):
        for owner in (('hospital-b', 'doctor-a'), ('hospital-a', 'doctor-b')):
            with self.assertRaises(NotFound):
                self.store.get(owner, self.record['draft_id'])
            self.assertEqual(self.store.list(owner), [])
            self.store.delete(owner, self.record['draft_id'])
        self.assertEqual(self.store.get(OWNER, self.record['draft_id'])['revision'], 1)

    def test_restart_expiry_and_audit_no_content(self):
        self.ready()
        restarted = Store(self.store.path)
        self.assertEqual(restarted.get(OWNER, self.record['draft_id']), self.record)
        audit = json.dumps(restarted.audit(OWNER), ensure_ascii=False)
        self.assertNotIn('咳嗽', audit)
        self.assertNotIn('第3位', audit)
        with patch('unicare_scribe.storage.time.time', return_value=self.record['expires_at'] + 1):
            with self.assertRaises(NotFound):
                restarted.get(OWNER, self.record['draft_id'])
        with restarted.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM operations').fetchone()[0], 0)

    def test_empty_owner_and_wrong_type_rejected(self):
        with self.assertRaises(ValueError):
            self.flow.create(('', 'd'), {'case_label': 'x'}, 'x')
        with self.assertRaises(ValueError):
            self.mutate('edit', fields={'diagnosis': {'primary': 3}})
        with self.assertRaises(ValueError):
            self.mutate('edit', fields={'visit_type': 'unknown'})

    def test_whitespace_required_field_blocks_confirmation(self):
        self.ready()
        self.mutate('edit', fields={'diagnosis': {'primary': '  ', 'others': []}})
        with self.assertRaises(Blocked):
            self.mutate('confirm', reviewed=True)

    def test_low_confidence_remains_warning_until_confirmed(self):
        with patch.object(self.flow.extractor, 'extract', return_value=[{'field': 'chief_complaint', 'value': '咳嗽三天', 'evidence': ['s01'], 'confidence': 0.2}]):
            self.mutate('extract', text='咳嗽三天')
        self.assertIn('low_confidence_unconfirmed', [f['rule_id'] for f in self.record['findings']])

    def test_explicit_confirmation_required(self):
        self.ready()
        with self.assertRaises(ValueError):
            self.mutate('confirm', reviewed=False)


if __name__ == '__main__':
    unittest.main()
