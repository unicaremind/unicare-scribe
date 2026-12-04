"""Pure F1 field editing; application must authenticate actor and commit with CAS."""
from copy import deepcopy
from ..contracts import parse
from .facts import require, build_coverage
from ..rendering import render
from ..qc.f1 import run_qc
from ..rendering.policy import check_binding
from .review_events import append_fact_event, validate_events


def apply_edits(snapshot, request, *, active_input=False, actor_id=None, policy=None):
    """Return a new revision, never mutate/reuse confirmation or extend expiry.

    The application binds request_id to its authenticated doctor event. Retained
    evidence on edited fields denotes original provenance, not automatic support
    for the new value. No arbitrary field/item relocation through replace.
    """
    snapshot = parse('facts','Snapshot',snapshot)
    request = parse('requests','EditFields',request)
    check_binding(snapshot, policy)
    require(not active_input, 'input_active')
    require(request['base_revision'] == snapshot['revision'], 'stale_revision')
    facts = {f['fact_id']:f for f in snapshot['facts']}
    require(len(facts) == len(snapshot['facts']), 'duplicate_fact_id')
    seen = set()
    for patch in request['edits']:
        fid = patch['fact_id']
        require(fid not in seen, 'duplicate_edit'); seen.add(fid)
        require(fid in facts, 'unknown_fact')
        old = facts[fid]
        require(patch['item_id'] == old['item_id'], 'edit_identity_mismatch')
        if patch['op'] == 'remove':
            del facts[fid]
        else:
            replacement = patch['replacement']
            require(replacement['item_id'] == old['item_id'] and replacement['field_key'] == old['field_key'], 'edit_identity_mismatch')
            updated = deepcopy(old); updated.update(replacement)
            updated.update(source='doctor_edited',review_status='reviewed',edit_event_id=request['request_id'])
            facts[fid] = parse('facts','Fact',updated)
    result = deepcopy(snapshot); result['revision'] += 1
    result['facts'] = list(facts.values())
    result['field_states'] = [dict(field_key=f['field_key'],item_id=f['item_id'],state='explicitly_denied' if f['polarity']=='denied' else 'present',fact_ids=[f['fact_id']]) for f in facts.values()]
    # A legacy pure caller without actor context can edit, but cannot earn review credit.
    edited = [f for f in result['facts'] if f['fact_id'] in seen]
    if actor_id is not None and edited:
        append_fact_event(result, actor_id, request['request_id'], 'edit_facts', edited)
    result['source_coverage'] = build_coverage(result['draft_id'],result['sources'],result['facts'],validate_events(result))
    rendered = render(result['facts'], policy=policy); result.update(body=rendered['body'],body_hash=rendered['body_hash'])
    result = parse('facts','Snapshot',result)
    return dict(snapshot=result,qc=run_qc(result, policy=policy),fact_spans=rendered['fact_spans'],invalidate_confirmations=True)
