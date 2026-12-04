import json
import uuid
from unittest.mock import patch

import unittest
import test_workflow as fixture
from test_workflow import OWNER, SPOKEN
from unicare_scribe.workflow import Blocked
from unicare_scribe.privacy import require_masked


class FollowUpTests(unittest.TestCase):
    setUp = fixture.WorkflowTests.setUp
    tearDown = fixture.WorkflowTests.tearDown
    ready = fixture.WorkflowTests.ready
    mutate = fixture.WorkflowTests.mutate

    def followup(self):
        self.record = self.flow.create(OWNER, {'case_label': '复诊第1位', 'department': '内科', 'doctor_name': '医生', 'visit_type': 'follow_up', 'patient_ref': 'a'*64}, 'followup-create')
        self.ready()

    def test_followup_requires_interval_changes(self):
        self.followup()
        with self.assertRaises(Blocked):
            self.mutate('confirm', reviewed=True)
        self.mutate('edit', fields={'interval_history': '上次诊疗后咳嗽减轻'})
        self.mutate('confirm', reviewed=True)
        self.assertIn('上次诊疗后咳嗽减轻', self.record['body_text'])

    def test_continue_previous_plan_must_be_explicit(self):
        self.followup()
        self.mutate('edit', fields={'interval_history': '症状减轻', 'plan': '继续原方案'})
        with self.assertRaises(Blocked):
            self.mutate('confirm', reviewed=True)
        self.mutate('adopt-plan', patient_ref='a'*64, record_id=str(uuid.uuid4()), plan_text='一周后复诊', reviewed=True)
        self.assertEqual(self.record['fields']['plan']['source'], 'picked_local')
        self.assertTrue(self.record['fields']['plan']['local_origin']['record_id'])
        self.mutate('confirm', reviewed=True)
        self.assertEqual(self.record['state'], 'confirmed')

    def test_history_binding_and_consent_enforced(self):
        self.followup()
        for patient, reviewed in (('b'*64, True), ('a'*64, False)):
            with self.assertRaises(ValueError):
                self.mutate('adopt-plan', patient_ref=patient, record_id=str(uuid.uuid4()), plan_text='复诊', reviewed=reviewed)
        self.mutate('edit', fields={'visit_type': 'first'})
        with self.assertRaises(ValueError):
            self.mutate('adopt-plan', patient_ref='a'*64, record_id=str(uuid.uuid4()), plan_text='复诊', reviewed=True)

    def test_chosen_plan_cannot_be_overwritten_by_model(self):
        self.followup()
        self.mutate('edit', fields={'medications': [{'name_as_spoken': '测试药', 'dose': '1片'}]})
        self.mutate('adopt-plan', patient_ref='a'*64, record_id=str(uuid.uuid4()), plan_text='一周后复诊', reviewed=True)
        self.assertNotIn('medications', self.record['fields'])
        self.mutate('extract', text='处置：两周后复诊。')
        self.assertEqual(self.record['fields']['plan']['value'], '一周后复诊')

    def test_raw_identifiers_never_reach_extractor_or_storage(self):
        before = self.store.get(OWNER, self.record['draft_id'])
        with patch.object(self.flow.extractor, 'extract') as extract:
            for transcript in ('姓名：张三，咳嗽三天', '联系13800138000', '身份证号：11010519491231002X', '邮箱 patient@example.com'):
                with self.assertRaises(ValueError):
                    self.mutate('extract', text=transcript)
            extract.assert_not_called()
        self.assertEqual(self.store.get(OWNER, self.record['draft_id']), before)
        with self.assertRaises(ValueError):
            self.mutate('edit', fields={'present_illness': '电话13800138000'})

    def test_placeholders_preserve_evidence_and_values(self):
        placeholder = '<PHI_ABCDEFGHIJKLMNOPABCDEFGH>'
        self.mutate('extract', text=f'现病史：姓名：{placeholder}，咳嗽三天。')
        self.assertFalse(self.record['rejected'])
        self.assertIn(placeholder, self.record['fields']['present_illness']['value'])
        require_masked({'text': '咳嗽三天，体温37.5度，用药0.5g，一天3次'})

    def test_visit_type_does_not_count_as_followup_arrangement(self):
        self.followup()
        self.mutate('edit', fields={'plan': '口服医生指定药物', 'interval_history': '上次复诊后症状减轻'}, pending_results=True)
        self.assertIn('pending_results_without_followup', [item['rule_id'] for item in self.record['findings']])
