"""Append a later dictation (补录) to an existing draft without touching what the doctor already has.

Rules:
- The new recording becomes one more immutable source. Nothing already in the snapshot changes:
  existing facts keep their text, semantics, review status and evidence; doctor exclusions stay.
- Candidates are extracted from the new source only and accepted with the same verbatim rules as the
  initial pass. Every accepted fact is pending review.
- A candidate for a single-valued field that already has a fact (e.g. a second 主诉) is not merged and not
  overwritten; its text simply stays unassigned in coverage for the doctor to classify or exclude.
  Repeated fields (diagnosis, medications, tests, procedures) get new items.
- Pure and deterministic given (snapshot, source, batch); the caller owns locking and CAS. Because
  evidence only points at the new source, the batch can be rebased onto whatever revision is current when
  the result is published, so doctor edits made while transcription ran never cause the dictation to be lost.
"""
from copy import deepcopy
from ..contracts import parse
from .facts import accept_candidates, require
from .review import _finish
from ..rendering.policy import check_binding

REPEATED = ('diagnosis.', 'plan.medications.', 'plan.tests', 'plan.procedures')


def append_source(snapshot, source, batch, *, policy=None):
    snapshot = deepcopy(parse('facts', 'Snapshot', snapshot))
    source = parse('facts', 'Source', source)
    check_binding(snapshot, policy)
    require(source['kind'] == 'audio', 'append_audio_only')
    require(source['expires_at'] == snapshot['expires_at'], 'source_ttl_mismatch')
    require(all(s['source_id'] != source['source_id'] for s in snapshot['sources']), 'duplicate_source')
    require(len(snapshot['sources']) < 256, 'too_many_sources')
    base = snapshot['revision']
    accepted = accept_candidates(snapshot['draft_id'], base, [source], dict(batch, base_revision=base))
    occupied = {(f['field_key'], f['item_id']) for f in snapshot['facts']}
    added, held = [], 0
    for fact in accepted['facts']:
        single = not fact['field_key'].startswith(REPEATED)
        if single and (fact['field_key'], None) in occupied:
            held += 1  # text stays unassigned; never merged into or replacing the doctor's fact
            continue
        added.append(fact)
    require(len(snapshot['facts']) + len(added) <= 256, 'too_many_facts')
    snapshot['revision'] = base + 1
    snapshot['sources'].append(source)
    snapshot['facts'].extend(added)
    snapshot['field_states'].extend(dict(field_key=f['field_key'], item_id=f['item_id'],
        state='explicitly_denied' if f['polarity'] == 'denied' else 'present', fact_ids=[f['fact_id']]) for f in added)
    rejected = [*snapshot.get('rejected_candidates', []), *accepted['rejected']]
    snapshot['rejected_candidates'] = rejected[-256:]
    result = _finish(snapshot, policy)
    result.update(added=len(added), held=held, rejected=len(accepted['rejected']))
    return result
