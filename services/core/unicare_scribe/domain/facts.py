"""Conservative F1 candidate acceptance. No semantic correctness claims."""
from collections import defaultdict
from copy import deepcopy
from uuid import uuid4
from ..contracts import ContractError, parse


class FactError(ContractError):
    pass


def require(value, code):
    if not value:
        raise FactError(code)


def index_sources(sources):
    index = {}
    for source in sources:
        source = parse('facts', 'Source', source)
        for segment in source['segments']:
            key = (source['source_id'], source['source_revision'], segment['segment_id'])
            require(key not in index, 'duplicate_source_segment')
            index[key] = (source['kind'], segment['text'])
    return index


def resolve_evidence(draft_id, reference, index):
    ref = parse('facts', 'EvidenceRef', reference)
    require(ref['draft_id'] == draft_id, 'cross_draft_evidence')
    key = (ref['source_id'], ref['source_revision'], ref['segment_id'])
    require(key in index, 'unknown_evidence_source')
    kind, text = index[key]
    require(0 <= ref['start'] < ref['end'] <= len(text), 'invalid_evidence_range')
    return kind, text[ref['start']:ref['end']]


def accept_candidates(draft_id, revision, sources, batch, *, new_id=lambda: str(uuid4())):
    """Initial batch only; server supplies scoped frozen sources and ID allocator.

    Only verbatim text candidates accepted in this first implementation. Quantity
    normalization requires a tested normalizer; rejected candidates remain visible
    via coverage, never silently inserted. Every accepted fact needs human review.
    """
    batch = parse('facts', 'CandidateBatch', batch)
    require(batch['base_revision'] == revision, 'stale_revision')
    index = index_sources(sources)
    candidate_ids = set(); group_ids = {}; slots = set(); facts = []; rejected = []
    used_ids = set()
    def allocate():
        value = new_id()
        require(value not in used_ids, 'duplicate_allocated_id')
        used_ids.add(value)
        return value
    for candidate in batch['candidates']:
        cid = candidate['candidate_id']
        require(cid not in candidate_ids, 'duplicate_candidate_id')
        candidate_ids.add(cid)
        try:
            quotations = [resolve_evidence(draft_id, ev, index) for ev in candidate['evidence']]
            require(len({kind for kind, _ in quotations}) == 1, 'mixed_source_kinds')
            value = candidate['value']
            require(value['kind'] == 'text', 'normalization_not_supported')
            # No substring-only acceptance: prevents dropping "考虑" or "无" inside a span.
            require(len(quotations) == 1 and value['text'] == quotations[0][1], 'non_verbatim_candidate')
            key = candidate['field_key']; group = candidate['candidate_item_key']
            repeated = key.startswith(('diagnosis.', 'plan.medications.', 'plan.tests', 'plan.procedures'))
            require((group is not None) == repeated, 'invalid_candidate_group')
            namespace = 'medication' if key.startswith('plan.medications.') else key.split('.')[0] if key.startswith('diagnosis.') else key
            item_id = None
            if repeated:
                grouping = (namespace, group)
                if grouping not in group_ids: group_ids[grouping] = allocate()
                item_id = group_ids[grouping]
            require((key, item_id) not in slots, 'duplicate_fact_slot')
            fact = {k:deepcopy(candidate[k]) for k in ('field_key','value','polarity','certainty','temporal_context','evidence')}
            fact.update(fact_id=allocate(), item_id=item_id,
                        source='transcribed' if quotations[0][0] == 'audio' else 'pasted', review_status='pending')
            facts.append(parse('facts', 'Fact', fact)); slots.add((key, item_id))
        except ContractError as exc:
            rejected.append({'candidate_id':cid, 'code':str(exc)})
    return {'facts':facts, 'rejected':rejected, 'source_coverage':build_coverage(draft_id, sources, facts)}


def source_revision_evidence(record):
    """Parsed revision requests/events use exactly one of the two source shapes."""
    return [record['evidence']] if 'evidence' in record else record['evidences']


def revoked_source_revision_ids(draft_id, review_events):
    """Validate append-only undo links before calculating source disposition."""
    seen={};revoked=set()
    for raw in review_events:
        event=parse('facts','ReviewEvent',raw)
        require(event['draft_id']==draft_id,'cross_draft_review_event')
        require(event['event_id'] not in seen,'duplicate_review_event')
        if event['kind']=='undo_source_revision':
            target=seen.get(event['target_event_id'])
            require(target is not None and target['kind']=='revise_source','invalid_source_revision_undo')
            require(target['revision']<event['revision'] and target.get('template_hash')==event.get('template_hash'),
                    'invalid_source_revision_undo')
            require(target['fact_reviews'][0]['fact_id']==event['fact_reviews'][0]['fact_id'],
                    'invalid_source_revision_undo')
            require(target['event_id'] not in revoked,'duplicate_source_revision_undo')
            revoked.add(target['event_id'])
        seen[event['event_id']]=event
    return revoked


def build_coverage(draft_id, sources, facts, review_events=()):
    """Partition every source segment; never erase uncovered prefixes or suffixes."""
    index = index_sources(sources)
    intervals = defaultdict(list)
    for fact in facts:
        for ev in fact['evidence']:
            resolve_evidence(draft_id, ev, index)
            key = (ev['source_id'], ev['source_revision'], ev['segment_id'])
            intervals[key].append((ev['start'], ev['end'], fact['fact_id']))
    revoked=revoked_source_revision_ids(draft_id,review_events)
    corrections = defaultdict(list)
    current_ids={f['fact_id'] for f in facts}
    exclusions = defaultdict(list)
    for raw in review_events:
        event = parse('facts', 'ReviewEvent', raw)
        if event['kind']=='revise_source':
            if event['event_id'] in revoked:continue
            require(event['draft_id']==draft_id,'cross_draft_review_event')
            fid=event['fact_reviews'][0]['fact_id']
            for ev in source_revision_evidence(event):
                resolve_evidence(draft_id,ev,index)
                if fid in current_ids:
                    key=(ev['source_id'],ev['source_revision'],ev['segment_id'])
                    a,b=ev['start'],ev['end']
                    require(not any(a<end and start<b for start,end,_ in intervals[key]),'correction_source_overlap')
                    require(not any(a<end and start<b for start,end,_,_ in corrections[key]),'correction_source_overlap')
                    corrections[key].append((a,b,fid,event['event_id']))
            continue
        if event['kind'] != 'exclude_source':
            continue
        require(event['draft_id'] == draft_id, 'cross_draft_review_event')
        ev = event['evidence']
        resolve_evidence(draft_id, ev, index)
        key = (ev['source_id'], ev['source_revision'], ev['segment_id'])
        a, b = ev['start'], ev['end']
        require(not any(a < end and start < b for start,end,_ in intervals[key]), 'cannot_exclude_extracted_fact')
        require(not any(a < end and start < b for start,end,_ in exclusions[key]), 'overlapping_exclusion')
        exclusions[key].append((a,b,event['event_id']))
    for key,values in corrections.items():
        for a,b,_,_ in values:
            require(not any(a<end and start<b for start,end,_ in exclusions[key]),'correction_source_overlap')
    result = []
    for key, (_, text) in index.items():
        boundaries = sorted({0, len(text)} | {x for start,end,_ in intervals[key] + exclusions[key] for x in (start,end)}
                            | {x for start,end,_,_ in corrections[key] for x in (start,end)})
        for start,end in zip(boundaries,boundaries[1:]):
            ids = sorted({fid for a,b,fid in intervals[key] if a <= start and b >= end})
            excluded = next((eid for a,b,eid in exclusions[key] if a <= start and b >= end), None)
            entry = {'evidence':dict(draft_id=draft_id,source_id=key[0],source_revision=key[1],segment_id=key[2],start=start,end=end),
                     'status':'extracted' if ids else 'doctor_excluded' if excluded else 'unassigned','fact_ids':ids}
            correction=next(((fid,eid) for a,b,fid,eid in corrections[key] if a<=start and b>=end),None)
            if correction:
                entry.update(status='doctor_revised',fact_ids=[correction[0]],doctor_event_id=correction[1])
            if excluded:
                entry['doctor_event_id'] = excluded
            result.append(entry)
    return result
