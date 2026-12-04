"""Adversarial checks for F1 artifacts, not production state-machine tests."""
import copy
import importlib.util
from pathlib import Path
import unittest
from jsonschema import ValidationError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('contract_checks', ROOT / 'scripts/check_contracts.py')
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


class TestContracts(unittest.TestCase):
    def setUp(self):
        self.normal = checks.load(ROOT / 'contracts/v1/examples/01-normal.json')

    def test_all_schemas_and_examples(self):
        checks.main()

    def test_untrusted_client_cannot_set_authority_fields(self):
        for key, value in [('source', 'doctor_edited'), ('product_mode', 'assistant'),
                           ('workspace_id', self.normal['handoff']['draft_id']), ('findings', [])]:
            request = copy.deepcopy(self.normal['create_request'])
            request[key] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                checks.validate('requests', 'CreateDraft', request)

    def test_partial_final_rejected(self):
        self.normal['handoff']['complete'] = False
        with self.assertRaises(ValidationError): checks.check_example(self.normal)

    def test_tampered_final_rejected(self):
        self.normal['handoff']['segments'][0]['text'] = '咳嗽五天'
        with self.assertRaisesRegex(ValueError, 'transcript_digest_mismatch'):
            checks.check_example(self.normal)

    def test_cross_task_and_invalid_evidence_ranges(self):
        for key, value, error in [('draft_id', self.normal['handoff']['recording_id'], 'cross_draft'),
                                  ('end', 999, 'evidence_range')]:
            b = copy.deepcopy(self.normal['bundles'][0])
            b['snapshot']['facts'][0]['evidence'][0][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, error): checks.check_bundle(b)

    def test_source_omission_rejected(self):
        b = self.normal['bundles'][0]
        b['snapshot']['source_coverage'].pop()
        with self.assertRaisesRegex(ValueError, 'missing_source_coverage'): checks.check_bundle(b)

    def test_empty_findings_does_not_prove_qc_complete(self):
        for key, value in [('status', 'running'), ('executed_rules', [])]:
            b = copy.deepcopy(self.normal['bundles'][0]); b['qc'][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'qc_'): checks.check_bundle(b)

    def test_empty_required_rules_rejected(self):
        b = self.normal['bundles'][0]; b['qc']['required_rules'] = []
        with self.assertRaises(ValidationError): checks.check_bundle(b)

    def test_device_must_bind_output_not_body_hash(self):
        b = self.normal['bundles'][0]
        self.assertNotEqual(b['snapshot']['body_hash'], b['prepared_output']['output_hash'])
        b['prepare']['output_hash'] = b['snapshot']['body_hash']
        with self.assertRaisesRegex(ValueError, 'output_binding_mismatch'): checks.check_bundle(b)

    def test_old_confirmation_cannot_bind_new_revision(self):
        e = checks.load(ROOT / 'contracts/v1/examples/02-doctor-correction.json')
        e['bundles'][1]['confirmation'] = e['bundles'][0]['confirmation']
        with self.assertRaisesRegex(ValueError, 'stale_revision'): checks.check_example(e)

    def test_unknown_must_not_claim_progress_or_replay(self):
        e = checks.load(ROOT / 'contracts/v1/examples/03-interrupted.json')
        e['events'][-1]['emitted_codepoints'] = 3
        with self.assertRaises(ValidationError): checks.check_example(e)
        e['events'][-1]['emitted_codepoints'] = None
        extra = copy.deepcopy(e['events'][1]); extra['event_id'] = e['handoff']['request_id']
        e['events'].append(extra)
        with self.assertRaisesRegex(ValueError, 'unknown_replayed'): checks.check_example(e)

    def test_candidate_cannot_claim_doctor_provenance(self):
        f = self.normal['bundles'][0]['snapshot']['facts'][0]
        candidate = {k:f[k] for k in ['field_key','value','polarity','certainty','temporal_context','evidence']}
        candidate.update(candidate_id='c1', candidate_item_key=None)
        checks.validate('facts', 'Candidate', candidate)
        candidate['source'] = 'doctor_edited'
        with self.assertRaises(ValidationError): checks.validate('facts', 'Candidate', candidate)

    def test_quantity_requires_decimal_string_and_unit(self):
        for value in [{'kind':'quantity','decimal':0.5,'unit':'g'},
                      {'kind':'quantity','decimal':'0.5'},
                      {'kind':'quantity','decimal':'0.50','unit':'g'}]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                checks.validate('facts', 'Value', value)
        checks.validate('facts', 'Value', {'kind':'quantity','decimal':'0.5','unit':'g'})

    def test_repeating_item_requires_stable_identity(self):
        f = self.normal['bundles'][0]['snapshot']['facts'][3]; f['item_id'] = None
        with self.assertRaises(ValidationError): checks.validate('facts', 'Fact', f)

    def test_deleted_fact_patch_cannot_hide_as_index(self):
        e = checks.load(ROOT / 'contracts/v1/examples/02-doctor-correction.json')['edit_request']
        e['edits'][0]['path'] = 'medications[0]'
        with self.assertRaises(ValidationError): checks.validate('requests', 'EditFields', e)


if __name__ == '__main__': unittest.main()
