"""Deterministic F1 rendering. Labels are grammatical, never clinical defaults."""
from copy import deepcopy
from hashlib import sha256
from ..contracts import parse
from ..domain.facts import require
from .policy import section_for, check_binding
from .formats import HEADINGS

LABELS = {
    'chief_complaint':'主诉', 'present_illness':'现病史', 'past_history':'既往史',
    'allergy':'过敏史', 'physical_exam':'体格检查', 'auxiliary':'辅助检查',
    'diagnosis.name':'诊断', 'plan.medications.name':'药名',
    'plan.medications.dose':'剂量', 'plan.medications.route':'途径',
    'plan.medications.frequency':'频次', 'plan.medications.duration':'疗程',
    'plan.tests':'检查', 'plan.procedures':'操作', 'plan.advice':'建议',
    'plan.follow_up':'随访', 'smoking_history':'吸烟史',
    'temperature':'体温', 'blood_pressure':'血压',
}


def text_hash(text):
    return sha256(text.encode('utf-8')).hexdigest()


def _layout(facts, field_keys, policy):
    """Validated, ordered field groups (a medication item is one group) — shared by render and HIS formats."""
    facts = [parse('facts', 'Fact', f) for f in facts]
    require(len({f['fact_id'] for f in facts}) == len(facts), 'duplicate_fact_id')
    require(len({(f['field_key'], f['item_id']) for f in facts}) == len(facts), 'duplicate_fact_slot')
    require(field_keys is None or (field_keys and len(set(field_keys)) == len(field_keys)
                                  and set(field_keys) <= set(LABELS)), 'invalid_output_fields')
    selected = facts if field_keys is None else [f for f in facts if f['field_key'] in field_keys]
    if field_keys is not None:
        require(set(field_keys) <= {f['field_key'] for f in selected}, 'empty_output_field')
    # Medication attributes cannot be detached from their drug name in selected output.
    medication_ids = {f['item_id'] for f in selected if f['field_key'].startswith('plan.medications.')}
    for item_id in medication_ids:
        require(any(f['item_id'] == item_id and f['field_key'] == 'plan.medications.name' for f in selected),
                'medication_name_missing')
    if policy is not None:
        selected.sort(key=lambda f:policy.sections.index(section_for(f['field_key'])))
    groups = {}
    for f in selected:
        key = ('medication', f['item_id']) if f['field_key'].startswith('plan.medications.') else (f['field_key'], f['item_id'])
        groups.setdefault(key, []).append(f)
    out = []
    for group in groups.values():
        # Keep item order; sort only attribute slots inside one medication.
        group.sort(key=lambda f:list(LABELS).index(f['field_key']))
        out.append(group)
    return out


def _label(f, policy):
    label = LABELS[f['field_key']]
    if policy is not None:
        labels = dict(policy.labels)
        section = section_for(f['field_key'])
        label = labels.get(f['field_key'], label)
        if f['field_key'] == 'diagnosis.name':
            label = labels['diagnosis']
        elif section == 'plan':
            label = labels['plan'] + '·' + label
    return label


def _text(f):
    value = f['value']
    text = value['text'] if value['kind'] == 'text' else value['decimal'] + ' ' + value['unit']
    # Reject layout injection; no silent deletion or clinical rewriting.
    require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in text), 'unsafe_fact_control')
    return text


def render(facts, *, field_keys=None, policy=None):
    """Preserve fact text and item grouping; return Unicode codepoint spans."""
    output = ''; spans = []
    for group in _layout(facts, field_keys, policy):
        if output: output += '\n'
        for n,f in enumerate(group):
            if n: output += '；'
            output += _label(f, policy) + '：'
            text = _text(f)
            start = len(output); output += text
            spans.append({'fact_id':f['fact_id'], 'start':start, 'end':len(output)})
    return {'body':output, 'body_hash':text_hash(output), 'fact_spans':spans}


def render_his(facts, *, field_keys, policy, fmt):
    """Hospital output format (rendering/formats.py): headings and separators only; fact text verbatim."""
    entries = []  # (heading label, value)
    for group in _layout(facts, field_keys, policy):
        first = group[0]
        if first['field_key'].startswith('plan.medications.'):
            label = fmt.label('medications', dict(policy.labels).get('medications', '用药') if policy is not None else '用药')
            if fmt.medication == 'compact':
                value = ' '.join(_text(f) for f in group)
            else:
                value = '；'.join(LABELS[f['field_key']] + '：' + _text(f) for f in group)
        else:
            key = 'diagnosis' if first['field_key'] == 'diagnosis.name' else first['field_key']
            default = _label(first, policy)
            if key not in dict(fmt.labels) and section_for(first['field_key']) == 'plan' and key != 'diagnosis':
                default = fmt.label('plan', default)
            label = fmt.label(key, default)
            value = _text(first)
        if fmt.merge and entries and entries[-1][0] == label:
            entries[-1][1].append(value)
        else:
            entries.append((label, [value]))
    pattern = HEADINGS[fmt.heading]
    lines = []
    for label, values in entries:
        if fmt.numbering and len(values) > 1:
            values = [f'{n}.{v}' for n, v in enumerate(values, 1)]
        lines.append(pattern.format(label) + fmt.join.join(values))
    return ('\n' * (1 + fmt.section_gap)).join(lines)


def prepare_output(snapshot, request, *, prepared_output_id, host_profile,
                   host_profile_version, expires_at, policy=None, output_format=None):
    """Pure byte preparation, no confirmation, lease, or device authorization.

    The application supplies authenticated device/profile and bounded expiry.
    F1 built-in profile uses a single field and semicolons; profile compatibility
    and target max length must still be checked by the eventual device adapter.
    """
    snapshot = parse('facts', 'Snapshot', snapshot)
    request = parse('requests', 'PrepareOutput', request)
    require(request['revision'] == snapshot['revision'], 'stale_revision')
    check_binding(snapshot, policy)
    current = render(snapshot['facts'], policy=policy)
    require(current['body'] == snapshot['body'] and current['body_hash'] == snapshot['body_hash'], 'body_mismatch')
    from datetime import datetime
    time = lambda x: datetime.fromisoformat(x.replace('Z','+00:00'))
    require(time(expires_at) <= time(snapshot['expires_at']), 'output_expiry_invalid')
    selected = render(snapshot['facts'], field_keys=request['field_keys'], policy=policy)
    # plain_lines (过渡输出, clipboard): one line per field as rendered, for pasting into the EMR by the doctor.
    # A hospital output format (layout only) applies to plain_lines and must be the one the device names.
    if output_format is not None:
        require(host_profile == 'plain_lines' and host_profile_version == output_format.profile_version, 'output_format_mismatch')
        final = render_his(snapshot['facts'], field_keys=request['field_keys'], policy=policy, fmt=output_format)
    else:
        final = selected['body'] if host_profile == 'plain_lines' else selected['body'].replace('\n','；')
    return parse('output','PreparedOutput', dict(
        prepared_output_id=prepared_output_id, draft_id=snapshot['draft_id'],revision=snapshot['revision'],
        body_hash=snapshot['body_hash'], output_kind=snapshot['output_kind'],field_keys=deepcopy(request['field_keys']),
        device_id=request['device_id'],host_profile=host_profile,host_profile_version=host_profile_version,
        final_utf8=final,output_hash=text_hash(final),byte_length=len(final.encode('utf-8')),expires_at=expires_at))
