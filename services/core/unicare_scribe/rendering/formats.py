"""医院输出格式 (HIS output formats) for 过渡输出 — layout only, never content.

A hospital pastes the confirmed note into its own EMR, whose templates expect their own headings and
separators. A format may change ONLY: the heading style, heading wording, blank lines between sections,
merging consecutive entries under one heading (optionally numbered), and whether a medication's attributes
are written compactly. Fact text is copied verbatim and nothing is added, reordered within a medication, or
dropped (tested). Section order stays the template's (RenderPolicy).

The format travels in the clipboard device's profile_version (``his:<id>@<v>``), so prepare and confirm
re-render with the same format and bind the same output hash; changing a format means a new version.
"""
import json
import re
from dataclasses import dataclass
from ..domain.facts import require

HEADINGS = {'colon':'{}：', 'bracket':'【{}】', 'ascii_colon':'{}: '}
JOINS = ('；', '，', '、', ' ')
MEDICATION_STYLES = ('labeled', 'compact')
# Keys a format may relabel: F1 field keys, the template's diagnosis/plan groups, and the medication line.
LABEL_KEYS = {'chief_complaint','present_illness','past_history','allergy','physical_exam','auxiliary','diagnosis',
              'plan','medications','plan.tests','plan.procedures','plan.advice','plan.follow_up','smoking_history',
              'temperature','blood_pressure'}
FORMAT_ID = re.compile(r'^[a-z0-9-]{1,20}@[0-9]{1,4}$')
SPEC_KEYS = {'name','heading','section_gap','merge','numbering','join','medication','labels'}
DEFAULT_VERSION = 'clipboard-1'


@dataclass(frozen=True)
class OutputFormat:
    format_id: str
    name: str
    heading: str
    section_gap: int
    merge: bool
    numbering: bool
    join: str
    medication: str
    labels: tuple[tuple[str, str], ...]

    @property
    def profile_version(self):
        return 'his:' + self.format_id

    def label(self, key, default):
        return dict(self.labels).get(key, default)


def _label_ok(v):
    return isinstance(v, str) and 1 <= len(v) <= 12 and not any(ch in v for ch in '：:【】\n\r\t') \
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in v)


def compile_format(format_id, spec):
    require(isinstance(format_id, str) and FORMAT_ID.match(format_id) is not None, 'invalid_output_format_id')
    require(isinstance(spec, dict) and set(spec) <= SPEC_KEYS, 'invalid_output_format')
    heading = spec.get('heading', 'colon')
    require(heading in HEADINGS, 'invalid_output_format_heading')
    gap = spec.get('section_gap', 0)
    require(gap in (0, 1) and type(gap) is int, 'invalid_output_format_gap')
    merge, numbering = spec.get('merge', False), spec.get('numbering', False)
    require(type(merge) is bool and type(numbering) is bool and (merge or not numbering), 'invalid_output_format_merge')
    join = spec.get('join', '；')
    require(join in JOINS, 'invalid_output_format_join')
    medication = spec.get('medication', 'labeled')
    require(medication in MEDICATION_STYLES, 'invalid_output_format_medication')
    labels = spec.get('labels', {})
    require(isinstance(labels, dict) and set(labels) <= LABEL_KEYS and all(_label_ok(v) for v in labels.values()),
            'invalid_output_format_labels')
    name = spec.get('name', format_id)
    require(isinstance(name, str) and 0 < len(name) <= 40, 'invalid_output_format_name')
    return OutputFormat(format_id, name, heading, gap, merge, numbering, join, medication, tuple(sorted(labels.items())))


def load_formats(path):
    """File: {"formats": {"<id>@<v>": spec}, "workspaces": {"<workspace uuid>": "<id>@<v>"}}.
    Returns (formats by profile_version, profile_version by workspace)."""
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    require(isinstance(data, dict) and set(data) <= {'formats', 'workspaces'}, 'invalid_output_formats_file')
    formats = {}
    for fid, spec in (data.get('formats') or {}).items():
        fmt = compile_format(fid, spec)
        formats[fmt.profile_version] = fmt
    workspaces = {}
    for ws, fid in (data.get('workspaces') or {}).items():
        require(isinstance(ws, str) and ('his:' + str(fid)) in formats, 'unknown_output_format')
        workspaces[ws] = 'his:' + fid
    return formats, workspaces
