from copy import deepcopy
from unittest import TestCase
from test_connotation_qc import FakeQC, snapshot, actor, DRAFT
from unicare_scribe.adapters.qc.meddocqc import ConnotationQC, MeddocqcClient
from unicare_scribe.application.errors import ApplicationError


class TestReportStructure(TestCase):
    def service(self, data):
        fake = FakeQC(); fake.reply = (200, data)
        return ConnotationQC(MeddocqcClient('http://qc', 'k', transport=fake))

    def test_malformed_full_reports_fail_safely_without_registering_trace(self):
        base = {'trace_id': 'trace', 't0': {'findings': []}}
        cases = [{}, {**base, 'trace_id': ''}, {**base, 't0': []},
                 {**base, 'limitations': 'secret'}, {**base, 'clinical_status': {}},
                 {**base, 't0': {'findings': 'secret'}},
                 {**base, 't0': {'findings': [None]}},
                 {**base, 't0': {'constraints_evaluated': True}},
                 {**base, 't0': {'constraints_evaluated': -1}},
                 {**base, 't0': {'constraints_evaluated': '5'}},
                 {**base, 't0': {'findings': [{'constraint_id': []}]}},
                 {**base, 't0': {'findings': [{'constraint_id': 'r', 'tier': 'T1'}]}}]
        for data in cases:
            with self.subTest(data=data):
                qc = self.service(data)
                with self.assertRaises(ApplicationError) as error:
                    qc.check(actor(), DRAFT, snapshot(), doc_type='outpatient_note')
                self.assertEqual((error.exception.code, error.exception.status), ('qc_unavailable', 503))
                self.assertEqual(qc.runs, {})

    def test_malformed_suggestions_do_not_crash_or_register_runs(self):
        for suggestion in ('secret', [], {'kind': {}}, {'options': {}},
                           {'options': [None]}, {'target_field': []}):
            qc = self.service({'trace_id': 'trace', 't0': {'findings': [
                {'constraint_id': 'r', 'suggestion': suggestion}]}})
            with self.assertRaises(ApplicationError):
                qc.check(actor(), DRAFT, snapshot(), doc_type='outpatient_note')
            self.assertEqual(qc.runs, {})

    def test_incremental_requires_a_findings_array(self):
        for data in ({}, {'findings': None}, {'findings': {}}, {'findings': [False]},
                     {'findings': [{'constraint_id': 'r', 'message': {}}]}):
            qc = self.service(data); s = snapshot()
            with self.assertRaises(ApplicationError) as error:
                qc.field_check(DRAFT, s, {'base_revision': 2, 'field_key': 'chief_complaint',
                                         'text': '咳嗽', 'fact_id': s['facts'][0]['fact_id']})
            self.assertEqual(error.exception.code, 'qc_unavailable')

    def test_valid_unknown_metadata_is_ignored_and_missing_counters_are_not_coverage(self):
        data = {'trace_id': 'trace', 't0': {'findings': []}, 'future_version': {'x': 1}}
        original = deepcopy(data)
        out = self.service(data).check(actor(), DRAFT, snapshot(), doc_type='outpatient_note')
        self.assertEqual(out['findings'], []); self.assertTrue(out['advisory_only'])
        self.assertEqual(out['constraints_evaluated'], 0)
        self.assertFalse(out['coverage_counts_reported'])
        self.assertEqual(data, original)
