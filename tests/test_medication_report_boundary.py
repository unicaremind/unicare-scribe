from copy import deepcopy
from unittest import TestCase
from test_medication_check import SNAP, KEY, fact
from unicare_scribe.adapters.safety.medication import MedicationCheck
from unicare_scribe.application.errors import ApplicationError


class TestMedicationReportBoundary(TestCase):
    def check(self, body, snap=SNAP):
        return MedicationCheck('http://med', KEY, transport=lambda payload: (200, body)).check(snap)

    def test_unknown_or_malformed_findings_are_counted_not_silently_passed(self):
        valid = {'code': 'duplicate_drug', 'severity': 'warn', 'drug': '阿莫西林胶囊', 'message': 'dup'}
        bad = [None, {**valid, 'code': []}, {**valid, 'severity': {}},
               {**valid, 'drug': '未发送药物'}, {**valid, 'message': {}},
               {**valid, 'related': []}, {**valid, 'classLabel': 'x' * 201}]
        out = self.check({'findings': [valid] + bad})
        self.assertEqual(len(out['findings']), 1)
        self.assertEqual(out['discarded_findings_count'], len(bad))
        self.assertFalse(out['normalization_complete'])

    def test_envelope_types_and_oversize_results_fail_safely(self):
        for body in ({'findings': [], 'reviewed': 'true'},
                     {'findings': [], 'rulesetVersion': {}},
                     {'findings': [None] * 65}):
            with self.assertRaises(ApplicationError) as error:
                self.check(body)
            self.assertEqual((error.exception.code, error.exception.status), ('medcheck_unavailable', 503))

    def test_input_limits_reject_before_external_call_instead_of_truncating(self):
        calls = []
        service = MedicationCheck('http://med', KEY, transport=lambda p: calls.append(p))
        for snap in ({'revision': 1, 'facts': [fact('m', 'plan.medications.name', '药' * 201)]},
                     {'revision': 1, 'facts': [fact(str(i), 'plan.medications.name', '药') for i in range(65)]},
                     {'revision': 1, 'facts': SNAP['facts'] + [fact('a', 'allergy', '史' * 201)]}):
            with self.assertRaises(ApplicationError) as error:
                service.check(snap)
            self.assertEqual((error.exception.code, error.exception.status), ('medcheck_input_too_long', 422))
        self.assertEqual(calls, [])

    def test_duplicate_names_never_choose_first_fact_or_allergy(self):
        snap = deepcopy(SNAP)
        snap['facts'] += [fact('m3', 'plan.medications.name', '阿莫西林胶囊', item='i3'),
                          fact('a3', 'allergy', '青霉素过敏')]
        original = deepcopy(snap)
        out = self.check({'findings': [{'code': 'allergy_conflict', 'severity': 'block',
                          'drug': '阿莫西林胶囊', 'related': '青霉素过敏'}]}, snap)
        f = out['findings'][0]
        self.assertIsNone(f['fact_id']); self.assertIsNone(f['item_id']); self.assertIsNone(f['allergy_fact_id'])
        self.assertTrue(out['normalization_complete'])
        self.assertEqual(snap, original)

    def test_empty_valid_report_is_normalized_without_claiming_clinical_pass(self):
        out = self.check({'findings': []})
        self.assertTrue(out['checked']); self.assertTrue(out['normalization_complete'])
        self.assertFalse(out['reviewed']); self.assertEqual(out['discarded_findings_count'], 0)
        self.assertNotIn('passed', out)
