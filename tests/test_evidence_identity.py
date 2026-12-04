"""证据的复合身份（ARCHITECTURE §4.3、对账 #16.1）。

只记 segment_id 会在两个地方悄悄出错，两条测试各盯一个：
补录产生重复的 s01、转写修订让同一个 id 指向不同的文本。
两种错都**不会报错** —— 引用还在、校验还过，指的却是别的话。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402

from unicare_scribe.evidence import Patch, check_patch  # noqa: E402
from unicare_scribe.models import (  # noqa: E402
    DocumentDraft, EvidenceRef, Segment, Source, as_evidence_ref,
)


def draft_two_recordings() -> DocumentDraft:
    """两段录音，各自都有 s01 —— 补录的常态。"""
    d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
    d.segments += [
        Segment(1, 0, 3, "咳嗽三周，加重两天", 0.95, recording_id="r1"),
        Segment(1, 0, 3, "血压一百四十，九十", 0.95, recording_id="r2"),
    ]
    return d


class TestCompositeIdentity(unittest.TestCase):
    def test_same_segment_id_in_two_recordings_resolves_correctly(self):
        d = draft_two_recordings()
        a = d.segment(EvidenceRef("r1", 1, "s01"))
        b = d.segment(EvidenceRef("r2", 1, "s01"))
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertNotEqual(a.text, b.text, "两段录音的 s01 被解析成了同一段")

    def test_evidence_bound_to_wrong_recording_is_rejected(self):
        """血压的证据指向 r1 —— r1 里根本没有血压，必须拒。

        只凭 s01 的实现会通过：r1 有 s01，查得到，然后拿咳嗽那句去比对。
        """
        d = draft_two_recordings()
        p = Patch("blood_pressure", "140/90 mmHg", Source.TRANSCRIBED,
                  (EvidenceRef("r1", 1, "s01"),))
        self.assertTrue(check_patch(p, d), "指错录音的证据没有被拒")

    def test_evidence_bound_to_right_recording_passes(self):
        d = draft_two_recordings()
        p = Patch("blood_pressure", "140/90", Source.TRANSCRIBED,
                  (EvidenceRef("r2", 1, "s01"),))
        self.assertEqual(check_patch(p, d), [])

    def test_stale_transcript_revision_is_rejected(self):
        """ASR 重跑产生 revision 2，指向 revision 1 的旧引用必须失效，
        而不是把旧偏移套到新文本上。"""
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        d.segments.append(Segment(1, 0, 3, "咳嗽三周", 0.95,
                                  recording_id="r1", transcript_revision=2))
        p = Patch("chief_complaint", "咳嗽 3 周", Source.TRANSCRIBED,
                  (EvidenceRef("r1", 1, "s01"),))
        reasons = check_patch(p, d)
        self.assertTrue(any("不存在" in r for r in reasons), reasons)


class TestBackwardCompatibility(unittest.TestCase):
    def test_bare_segment_id_still_works_for_single_recording(self):
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        d.segments.append(Segment(1, 0, 3, "咳嗽三周", 0.95))
        p = Patch("chief_complaint", "咳嗽 3 周", Source.TRANSCRIBED, ("s01",))
        self.assertEqual(check_patch(p, d), [])

    def test_as_evidence_ref_normalizes(self):
        self.assertEqual(as_evidence_ref("s01"), EvidenceRef("r1", 1, "s01"))
        ref = EvidenceRef("r9", 3, "s07", 2, 5)
        self.assertIs(as_evidence_ref(ref), ref)

    def test_slice_uses_codepoints(self):
        """[start,end) 是码点区间，不是 UTF-16 offset。"""
        ref = EvidenceRef("r1", 1, "s01", 0, 2)
        self.assertEqual(ref.slice("咳嗽三周"), "咳嗽")


if __name__ == "__main__":
    unittest.main()
