"""Compile approved base/overlay configuration to an immutable F1 rendering policy.

Does not assert that the example hospital template has external approval.
"""
from dataclasses import dataclass
from ..domain.facts import require

# Legacy template field -> canonical F1 field group. Never copy clinical defaults.
GROUPS = {
    'chief_complaint':('chief_complaint',), 'present_illness':('present_illness',),
    'past_history':('past_history',), 'smoking_history':('smoking_history',),
    'physical_exam':('physical_exam',), 'temperature':('temperature',),
    'blood_pressure':('blood_pressure',), 'auxiliary':('auxiliary',),
    'diagnosis':('diagnosis.name',),
    'plan':('plan.medications.name','plan.medications.dose','plan.medications.route',
            'plan.medications.frequency','plan.medications.duration','plan.tests',
            'plan.procedures','plan.advice','plan.follow_up'),
    'medications':('plan.medications.name','plan.medications.dose','plan.medications.route',
                   'plan.medications.frequency','plan.medications.duration'),
    'examinations':('plan.tests',),
}
# Values stay in HIS or authenticated metadata, not patient-fact required fields.
METADATA_FIELDS = {'visit_type','visit_date','department','doctor_signature'}
# Template sections/fields the frozen F1 fact model has no field_key for. They render
# empty here and are enforced by the v1 workflow instead; F1 must not claim to check them.
UNMAPPED_FIELDS = {'interval_history'}
DOC_TYPES = frozenset({'outpatient_note','emergency_note'})
SECTIONS = {'chief_complaint','present_illness','interval_history','past_history',
            'physical_exam','auxiliary','diagnosis','plan'}


@dataclass(frozen=True)
class RenderPolicy:
    template_hash: str
    sections: tuple[str, ...]
    labels: tuple[tuple[str, str], ...]
    required_groups: tuple[tuple[str, ...], ...]
    source_policies: tuple[tuple[str, tuple[str, ...]], ...]
    max_chars: tuple[tuple[str, int], ...]


def compile_policy(template):
    from ..template import compute_hash
    # Document types that share the frozen F1 fact field set. New types needing new field_keys
    # (e.g. progress notes) require a contract change first, not just a template.
    require(template.doc_type in DOC_TYPES, 'unsupported_doc_type')
    require(template.effective_hash == compute_hash(template), 'template_mutated')
    require(len(set(template.sections)) == len(template.sections), 'duplicate_template_section')
    require(set(template.sections) == SECTIONS, 'unsupported_template_sections')
    labels=[]; required=[]; policies={}; limits=[]
    for key,spec in template.fields.items():
        require(type(spec.get('required',False)) is bool, 'invalid_required_flag')
        require(key in GROUPS or key in METADATA_FIELDS or key in UNMAPPED_FIELDS, 'unsupported_template_field')
        if key in UNMAPPED_FIELDS:
            # No field_key can satisfy it, so a required flag would be unsatisfiable.
            require(not spec.get('required'), 'unmapped_template_field_required')
            continue
        if key in METADATA_FIELDS:continue
        require('default' not in spec, 'clinical_template_default')
        label=spec.get('label',key)
        require(isinstance(label,str) and 0 < len(label) <= 80 and not any(ord(c)<32 for c in label), 'invalid_template_label')
        labels.append((key,label))
        if spec.get('required'):required.append(GROUPS[key])
        allowed=set(spec.get('source_policy',('transcribed','doctor_edited')))
        # F1 paste is a current-task source, not picked_local/history reuse.
        if 'transcribed' in allowed:allowed.add('pasted')
        allowed &= {'transcribed','pasted','doctor_edited'}
        for field in GROUPS[key]:
            policies[field] = policies.get(field, allowed) & allowed
        if 'max_chars' in spec:
            n=spec['max_chars'];require(type(n) is int and n>0, 'invalid_max_chars')
            limits.append((key,n))
    for phrases in template.phrases.values():
        require(not phrases.get('none'), 'clinical_template_default')
    for op in template.applied_ops:
        # Legacy free-phrase composition is not an F1 execution path.
        if op['op']=='set_phrase':
            require(op['section']=='plan' and op['key']=='follow_up' and op['value']=='{follow_up}', 'unsafe_phrase_override')
    required_keys = {'chief_complaint','present_illness','physical_exam','diagnosis','plan'}
    require(required_keys <= set(template.locked_fields), 'missing_locked_fields')
    require(all(template.fields.get(k,{}).get('required') is True for k in required_keys), 'required_template_field_missing')
    return RenderPolicy(template.effective_hash.removeprefix('sha256:'),tuple(template.sections),tuple(labels),
                        tuple(required),tuple((k,tuple(sorted(v))) for k,v in sorted(policies.items())),tuple(limits))


def section_for(field):
    if field.startswith('plan.'):return 'plan'
    if field.startswith('diagnosis.'):return 'diagnosis'
    if field in ('allergy','smoking_history'):return 'past_history'
    if field in ('temperature','blood_pressure'):return 'physical_exam'
    return field


def check_binding(snapshot, policy):
    expected=snapshot.get('template_hash')
    require((expected is None and policy is None) or
            (policy is not None and expected == policy.template_hash), 'template_binding_mismatch')
