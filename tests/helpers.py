from __future__ import annotations

import _bootstrap  # noqa: F401
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from unicare_scribe.models import DocumentDraft, Field, Segment, Source  # noqa: E402


def draft(*texts: str, **kw) -> DocumentDraft:
    d = DocumentDraft(draft_id="d1", tenant_id="h1", doctor_id="doc1", **kw)
    for i, t in enumerate(texts, start=1):
        d.segments.append(Segment(seq=i, t0=float(i), t1=float(i) + 1, text=t, confidence=0.95))
    return d


def f(value, source=Source.TRANSCRIBED, evidence=(), confidence=None) -> Field:
    return Field(value=value, source=source, evidence=list(evidence), confidence=confidence)
