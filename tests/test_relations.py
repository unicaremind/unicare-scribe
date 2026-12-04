"""药物关系校验（ARCHITECTURE §4.4 / 对账 #3）。

这一层存在的全部理由是一个反例：token 子集校验对
「0.5g 7天」被写成「7g 3天」完全无感 —— 数字一个不少，关系全错。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402

from unicare_scribe.composer_guard import (  # noqa: E402
    check_medication_relations, expected_pairs, scan_body, value_unit_pairs,
)
from unicare_scribe.models import DocumentDraft, Field, Segment, Source  # noqa: E402


def draft(*meds) -> DocumentDraft:
    d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
    d.segments.append(Segment(1, 0, 1, "医嘱如上", 0.95))
    d.draft_state["medications"] = Field(value=list(meds), source=Source.TRANSCRIBED,
                                         evidence=["s01"])
    return d


AMOX = {"item_id": "m1", "name_as_spoken": "阿莫西林", "name_normalized": "阿莫西林胶囊",
        "dose": "0.5g", "frequency": "每日3次", "duration": "7天"}
AMBRO = {"item_id": "m2", "name_as_spoken": "氨溴索", "name_normalized": "氨溴索片",
         "dose": "30mg", "frequency": "每日2次", "duration": "5天"}


class TestPairs(unittest.TestCase):
    def test_slot_units_drop_the_period_in_frequency(self):
        """「一天三次」里的 1天 不是量，是"每天"的一部分。

        不排掉它，干净的病历会被判关系错 —— 而误报会让整条规则被当噪声关掉。
        """
        self.assertIn(("1", "天"), value_unit_pairs("一天三次"))
        got = expected_pairs({"dose": "", "frequency": "一天三次", "duration": ""})
        self.assertEqual(got, {("3", "次")})

    def test_unit_aliases(self):
        self.assertEqual(expected_pairs({"dose": "0.5 克"}), {("0.5", "g")})
        self.assertEqual(expected_pairs({"duration": "七天"}), {("7", "天")})


class TestRelations(unittest.TestCase):
    def test_correct_body_passes(self):
        d = draft(AMOX)
        self.assertEqual(check_medication_relations(
            "处置：阿莫西林胶囊 0.5g 每日3次，口服 7 天。", d), [])

    def test_scrambled_dose_and_duration_is_caught(self):
        """本层存在的理由。集合校验对这句话返回空。"""
        d = draft(AMOX)
        body = "处置：阿莫西林胶囊 7g 每日 0.5 次，口服 3 天。"
        self.assertEqual([v for v in scan_body(body, d) if v.kind == "number"], [],
                         "集合校验本来就抓不到 —— 这正是关系层的意义")
        got = {v.token for v in check_medication_relations(body, d)}
        self.assertEqual(got, {"0.5g", "3次", "7天"})

    def test_cross_medication_swap_is_caught(self):
        """两个药的剂量互换 —— 每个数都还在，绑错了人。"""
        d = draft(AMOX, AMBRO)
        body = "处置：阿莫西林胶囊 30mg 每日3次，7天；氨溴索片 0.5g 每日2次，5天。"
        v = check_medication_relations(body, d)
        msgs = " ".join(str(x) for x in v)
        self.assertIn("30mg", msgs)
        self.assertIn("0.5g", msgs)
        self.assertTrue(any("另一药的" in str(x) for x in v),
                        f"互换没有被识别为串药：{msgs}")

    def test_two_medications_written_correctly_pass(self):
        d = draft(AMOX, AMBRO)
        body = "处置：阿莫西林胶囊 0.5g 每日3次，7天；氨溴索片 30mg 每日2次，5天。"
        self.assertEqual(check_medication_relations(body, d), [])

    def test_drug_absent_from_body_is_not_a_relation_error(self):
        """漏写是覆盖问题，不是关系问题。两件事分开，失败原因才读得懂。"""
        d = draft(AMOX, AMBRO)
        body = "处置：阿莫西林胶囊 0.5g 每日3次，7天。"
        self.assertEqual(check_medication_relations(body, d), [])

    def test_no_medications_no_check(self):
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        self.assertEqual(check_medication_relations("随便什么正文 3 天", d), [])


if __name__ == "__main__":
    unittest.main()
