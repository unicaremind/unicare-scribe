from copy import deepcopy
from unittest import TestCase
from test_connotation_qc import snapshot, actor, DRAFT, FakeQC
from unicare_scribe.adapters.qc.meddocqc import (
    ConnotationQC, MeddocqcClient, nine_fields, locate, verified_evidence)


class TestQCEvidence(TestCase):
    def test_exact_unicode_span_and_strict_integer_offsets(self):
        fields = {'主诉': '咳嗽😀三天'}
        valid = {'field': '主诉', 'start': 2, 'end': 3, 'quote': '😀'}
        self.assertEqual(verified_evidence([valid], fields), [valid])
        invalid = [None, {}, {**valid, 'start': True}, {**valid, 'end': 3.0},
                   {**valid, 'start': -1}, {**valid, 'end': 99},
                   {**valid, 'end': 2}, {**valid, 'quote': '头痛'},
                   {**valid, 'field': []}, {**valid, 'field': '其他'}]
        self.assertEqual(verified_evidence(invalid, fields), [])
        for value in (None, {}, 'quoted'):
            self.assertEqual(verified_evidence(value, fields), [])

    def test_cross_fact_and_prefix_spans_do_not_select_first_fact(self):
        s = snapshot(); fields, pieces = nine_fields(s)
        exam = [p for p in pieces if p[0] == '体格检查']
        self.assertEqual(locate('体格检查', exam[0][1], exam[0][2], pieces), exam[0][3])
        self.assertIsNone(locate('体格检查', exam[0][1], exam[1][2], pieces))
        self.assertIsNone(locate('体格检查', 0, exam[0][2], pieces))
        self.assertIsNone(locate('体格检查', exam[0][1], exam[0][1], pieces))

    def test_full_report_never_relays_forged_anchor_or_provider_fact_id(self):
        s = snapshot(); original = deepcopy(s)
        for evidence in ([{'field': '主诉', 'start': 0, 'end': 2, 'quote': '头痛'}],
                         [{'field': '主诉', 'start': '0', 'end': 2, 'quote': '咳嗽'}],
                         [{'field': '主诉', 'start': 0, 'end': 999, 'quote': '咳嗽'}], []):
            fake = FakeQC()
            fake.reply = (200, {'trace_id': 'test', 't0': {'findings': [{
                'constraint_id': 'rule', 'tier': 'T0', 'severity': 'WARNING',
                'message': 'advisory', 'fact_id': 'forged', 'evidence': evidence}]}})
            qc = ConnotationQC(MeddocqcClient('http://qc', 'k', transport=fake))
            f = qc.check(actor(), DRAFT, s, doc_type='outpatient_note')['findings'][0]
            self.assertEqual(f['anchor_status'], 'unavailable')
            self.assertIsNone(f['field']); self.assertIsNone(f['quote']); self.assertIsNone(f['fact_id'])
        self.assertEqual(s, original)

    def test_verified_cross_fact_quote_remains_field_level(self):
        s = snapshot(); fields, _ = nine_fields(s); text = fields['体格检查']
        fake = FakeQC(); fake.reply = (200, {'trace_id': 'test', 't0': {'findings': [{
            'constraint_id': 'rule', 'evidence': [{'field': '体格检查', 'start': 0,
                                                 'end': len(text), 'quote': text}]}]}})
        qc = ConnotationQC(MeddocqcClient('http://qc', 'k', transport=fake))
        f = qc.check(actor(), DRAFT, s, doc_type='outpatient_note')['findings'][0]
        self.assertEqual((f['anchor_status'], f['field'], f['quote']), ('verified', '体格检查', text))
        self.assertIsNone(f['fact_id'])

    def test_incremental_only_returns_verified_requested_field_quotes(self):
        s = snapshot(); submitted = []
        def transport(path, payload):
            submitted.append(payload)
            return 200, {'findings': [
                {'constraint_id': 'bad', 'evidence': [{'field': '主诉', 'start': 0, 'end': 2, 'quote': '头痛'}]},
                {'constraint_id': 'good', 'evidence': [{'field': '主诉', 'start': 0, 'end': 2, 'quote': '咳嗽'}]},
                {'constraint_id': 'other', 'evidence': [{'field': '现病史', 'start': 0, 'end': 2, 'quote': '咳嗽'}]}]}
        qc = ConnotationQC(MeddocqcClient('http://qc', 'k', transport=transport))
        out = qc.field_check(DRAFT, s, {'base_revision': 2, 'field_key': 'chief_complaint',
                                      'text': '咳嗽', 'fact_id': s['facts'][0]['fact_id']})
        self.assertEqual([h['constraint_id'] for h in out['hints']], ['good'])
        self.assertEqual(out['hints'][0]['anchor_status'], 'verified')
        self.assertEqual(out['evidence_unavailable_count'], 1)
        self.assertEqual(submitted[0]['fields']['主诉'], '咳嗽')
