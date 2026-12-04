#!/usr/bin/env python3
"""Offline F1 contract/fixture checks; not an API, QC engine or Hub simulator."""
from __future__ import annotations
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / 'contracts' / 'v1'


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def transcript_digest(segments):
    return digest(json.dumps(segments, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False))


def require(condition, code):
    if not condition:
        raise ValueError(code)


def validate(document, definition, instance):
    schema = load(CONTRACTS / (document + '.schema.json'))
    schema['$ref'] = '#/$defs/' + definition
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(instance)


def unique_index(items, key, code):
    result = {key(x): x for x in items}
    require(len(result) == len(items), code)
    return result


def check_bundle(bundle):
    for key, doc, definition in [
        ('snapshot', 'facts', 'Snapshot'), ('qc', 'output', 'QCRun'),
        ('prepared_output', 'output', 'PreparedOutput'),
        ('confirm_request', 'requests', 'Confirm'),
        ('confirmation', 'output', 'Confirmation'), ('prepare', 'output', 'Prepare')]:
        validate(doc, definition, bundle[key])
    s, q, p, c, req, wire = (bundle[k] for k in
        ['snapshot', 'qc', 'prepared_output', 'confirmation', 'confirm_request', 'prepare'])
    require(digest(s['body']) == s['body_hash'], 'body_hash_mismatch')
    sources = unique_index(s['sources'], lambda x: (x['source_id'], x['source_revision']), 'duplicate_source')
    facts = unique_index(s['facts'], lambda x: x['fact_id'], 'duplicate_fact')
    unique_index(s['facts'], lambda x: (x['field_key'], x['item_id']), 'duplicate_field_item')
    spans = {}
    for key, source in sources.items():
        require(source['expires_at'] == s['expires_at'], 'source_ttl_mismatch')
        for seg_id, seg in unique_index(source['segments'], lambda x: x['segment_id'], 'duplicate_segment').items():
            spans[key + (seg_id,)] = seg['text']
    def evidence(ref):
        require(ref['draft_id'] == s['draft_id'], 'cross_draft_evidence')
        text = spans.get((ref['source_id'], ref['source_revision'], ref['segment_id']))
        require(text is not None, 'unknown_evidence_source')
        require(0 <= ref['start'] < ref['end'] <= len(text), 'evidence_range_invalid')
        return (ref['source_id'], ref['source_revision'], ref['segment_id'])
    for fact in facts.values():
        for ev in fact['evidence']:
            evidence(ev)
    unique_index(s['field_states'], lambda x: (x['field_key'], x['item_id']), 'duplicate_field_state')
    stated_facts = set()
    for state in s['field_states']:
        for fid in state['fact_ids']:
            require(fid in facts, 'unknown_state_fact')
            f = facts[fid]
            require((f['field_key'], f['item_id']) == (state['field_key'], state['item_id']), 'state_identity_mismatch')
            if state['state'] == 'explicitly_denied':
                require(f['polarity'] == 'denied', 'denial_state_mismatch')
            stated_facts.add(fid)
    require(stated_facts == set(facts), 'missing_fact_state')
    covered = {key: set() for key in spans}
    for coverage in s['source_coverage']:
        key = evidence(coverage['evidence'])
        require(all(f in facts for f in coverage['fact_ids']), 'unknown_coverage_fact')
        covered[key].update(range(coverage['evidence']['start'], coverage['evidence']['end']))
        require(coverage['status'] != 'unassigned', 'unresolved_coverage')
    require(all(len(covered[k]) == len(text) for k, text in spans.items()), 'missing_source_coverage')
    require(q['status'] == 'completed', 'qc_incomplete')
    require(set(q['required_rules']) <= set(q['executed_rules']), 'qc_rules_missing')
    require(q['release_bundle_id'] == s['release_bundle_id'], 'bundle_mismatch')
    require(not any(f['status'] == 'open' and f['severity'] in ('BLOCK', 'WARN') for f in q['findings']), 'qc_unresolved')
    for x in (q, p, c, wire):
        require(x['draft_id'] == s['draft_id'] and x['revision'] == s['revision'], 'stale_revision')
    for x in (q, p, c, req):
        require(x['body_hash'] == s['body_hash'], 'body_binding_mismatch')
    require(req['revision'] == s['revision'], 'stale_revision')
    require(req['qc_run_id'] == c['qc_run_id'] == q['qc_run_id'], 'qc_binding_mismatch')
    for x in (c, req, wire):
        require(x['prepared_output_id'] == p['prepared_output_id'], 'prepared_binding_mismatch')
    require(digest(p['final_utf8']) == p['output_hash'], 'output_hash_mismatch')
    require(len(p['final_utf8'].encode('utf-8')) == p['byte_length'] == wire['byte_length'], 'byte_length_mismatch')
    require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in p['final_utf8']), 'unsafe_output_control')
    for x in (c, wire):
        for k in ('output_hash', 'device_id', 'host_profile', 'host_profile_version'):
            require(x[k] == p[k], 'output_binding_mismatch')
    timestamp = lambda x: datetime.fromisoformat(x.replace('Z', '+00:00'))
    require(timestamp(c['expires_at']) <= timestamp(p['expires_at']) <= timestamp(s['expires_at']), 'output_expiry_invalid')
    require(timestamp(wire['expires_at']) <= timestamp(p['expires_at']), 'wire_expiry_invalid')
    # Fixture renderer only: field order follows snapshot; no clinical normalization.
    expected_body = '\n'.join(f['value']['text'] for f in s['facts'])
    require(s['body'] == expected_body, 'fixture_render_mismatch')
    require(set(p['field_keys']) <= {f['field_key'] for f in s['facts']}, 'unknown_output_field')
    expected_output = '；'.join(f['value']['text'] for f in s['facts'] if f['field_key'] in p['field_keys'])
    require(p['final_utf8'] == expected_output, 'fixture_output_mismatch')


def check_example(example):
    validate('requests', 'CreateDraft', example['create_request'])
    h, receipt = example['handoff'], example['receipt']
    validate('handoff', 'Final', h)
    validate('handoff', 'Receipt', receipt)
    unique_index(h['segments'], lambda x: x['segment_id'], 'duplicate_segment')
    require(transcript_digest(h['segments']) == h['transcript_digest'], 'transcript_digest_mismatch')
    for k in ('request_id', 'recording_id', 'source_id', 'transcript_revision', 'transcript_digest'):
        require(h[k] == receipt[k], 'handoff_receipt_mismatch')
    previous = None
    for bundle in example['bundles']:
        check_bundle(bundle)
        s = bundle['snapshot']
        require(s['draft_id'] == h['draft_id'], 'handoff_draft_mismatch')
        source = s['sources'][0]
        require(source['source_id'] == h['source_id'] and source['recording_id'] == h['recording_id']
                and source['source_revision'] == h['transcript_revision'] and source['segments'] == h['segments'], 'handoff_source_mismatch')
        created = datetime.fromisoformat(example['created_at'].replace('Z', '+00:00'))
        expires = datetime.fromisoformat(s['expires_at'].replace('Z', '+00:00'))
        require(created < expires <= created + timedelta(hours=24), 'draft_ttl_invalid')
        if previous:
            require(s['revision'] == previous['revision'] + 1, 'revision_gap')
            require(s['expires_at'] == previous['expires_at'], 'edit_extends_ttl')
        previous = s
    if 'edit_request' in example:
        validate('requests', 'EditFields', example['edit_request'])
        old, new = example['bundles']
        require(example['edit_request']['base_revision'] == old['snapshot']['revision'], 'edit_base_mismatch')
        require(example['invalidated_confirmation_id'] == old['confirmation']['confirmation_id']
                != new['confirmation']['confirmation_id'], 'old_confirmation_reused')
        old_facts = {f['fact_id']: f for f in old['snapshot']['facts']}
        new_facts = {f['fact_id']: f for f in new['snapshot']['facts']}
        edited = set()
        for patch in example['edit_request']['edits']:
            fid = patch['fact_id']; edited.add(fid)
            require(fid in old_facts and patch['item_id'] == old_facts[fid]['item_id'], 'edit_identity_mismatch')
            require(patch['op'] == 'replace', 'unsupported_fixture_edit')
            for k, value in patch['replacement'].items():
                require(new_facts[fid][k] == value, 'edit_result_mismatch')
            require(new_facts[fid]['source'] == 'doctor_edited'
                    and new_facts[fid]['edit_event_id'] == example['edit_request']['request_id'], 'edit_provenance_mismatch')
        require(all(new_facts[fid] == f for fid, f in old_facts.items() if fid not in edited), 'unrequested_edit')
    events = example['events']; current = example['bundles'][-1]
    unique_index(events, lambda x: x['event_id'], 'duplicate_event')
    for e in events:
        validate('output', 'InjectionEvent', e)
        require(e['injection_id'] == current['prepare']['injection_id'], 'event_injection_mismatch')
        pos = e['emitted_codepoints']
        require(pos is None or pos <= len(current['prepared_output']['final_utf8']), 'progress_invalid')
    if example['expected_action'] == 'manual_reconcile_no_automatic_replay':
        require([e['status'] for e in events] == ['RECEIVED', 'OUTPUTTING', 'UNKNOWN'], 'unknown_replayed')
        require(example['handoff_replay'] == h and example['expected_replay_receipt'] == receipt, 'replay_changed')
    else:
        require([e['status'] for e in events] == ['RECEIVED', 'OUTPUTTING', 'EMITTED'], 'event_sequence_invalid')
        require(events[-1]['emitted_codepoints'] == len(current['prepared_output']['final_utf8']), 'emitted_length_invalid')


def main():
    schemas = list(CONTRACTS.glob('*.schema.json'))
    require(len(schemas) == 4, 'missing_schema')
    for path in schemas:
        Draft202012Validator.check_schema(load(path))
    examples = list((CONTRACTS / 'examples').glob('*.json'))
    require(len(examples) == 3, 'missing_example')
    for path in examples:
        check_example(load(path))
    print(f'OK: {len(schemas)} schemas, {len(examples)} synthetic contract examples; no live-service/device verification.')


if __name__ == '__main__':
    main()
