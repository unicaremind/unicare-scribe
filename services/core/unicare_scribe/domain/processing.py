"""Initial extraction -> validated facts -> deterministic body -> explicit QC."""
from copy import deepcopy
from ..contracts import parse
from .facts import accept_candidates, require
from ..rendering import render
from ..qc.f1 import run_qc


def process_initial(draft_id, revision, release_bundle_id, visit_type, expires_at,
                    sources, candidates, *, policy=None):
    """Pure scoped input; callers own authentication, TTL checks and revision CAS.

    Empty acceptance produces an editable empty snapshot with blocking QC.
    Sources and rejected candidates remain available for explicit doctor repair.
    """
    accepted = accept_candidates(draft_id,revision,sources,candidates)
    rendered = render(accepted['facts'], policy=policy)
    for source in sources:
        require(source['expires_at'] == expires_at, 'source_ttl_mismatch')
    states = [dict(field_key=f['field_key'],item_id=f['item_id'],state='explicitly_denied' if f['polarity']=='denied' else 'present',
                   fact_ids=[f['fact_id']]) for f in accepted['facts']]
    snapshot = parse('facts','Snapshot',dict(draft_id=draft_id,revision=revision + 1,
        release_bundle_id=release_bundle_id,output_kind='note_draft',visit_type=visit_type,expires_at=expires_at,
        sources=deepcopy(sources),facts=accepted['facts'],source_coverage=accepted['source_coverage'],
        field_states=states,rejected_candidates=accepted['rejected'],body=rendered['body'],body_hash=rendered['body_hash']))
    if policy is not None:
        snapshot['template_hash'] = policy.template_hash
    return dict(state='REVIEW_REQUIRED',snapshot=snapshot,qc=run_qc(snapshot, policy=policy),
                rejected=accepted['rejected'],fact_spans=rendered['fact_spans'])
