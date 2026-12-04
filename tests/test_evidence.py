from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402
from helpers import draft  # noqa: E402

from unicare_scribe.errors import EvidenceRejected  # noqa: E402
from unicare_scribe.evidence import (  # noqa: E402
    Patch, check_patch, normalize, numeric_tokens, verify_patch,
)
from unicare_scribe.models import Source  # noqa: E402


class TestNormalize(unittest.TestCase):
    def test_fullwidth_and_space(self):
        # NFKC 会把 ℃ 拆成 °C，这是期望行为：归一化只服务于比对，
        # 落库正文永远保留医生说的样子。
        self.assertEqual(normalize("３７．５　℃"), "37.5°c")

    def test_chinese_numerals(self):
        self.assertEqual(normalize("三周"), "3周")
        self.assertEqual(normalize("十五天"), "15天")
        self.assertEqual(normalize("二十三次"), "23次")

    def test_chinese_decimals(self):
        # 回归：golden case02 逼出来的。医生说"零点五克"，抽取器写"0.5g"，
        # 早期实现归一化成"0点5"，于是数字硬锚把合法抽取判成编造。
        self.assertEqual(normalize("零点五克"), "0.5克")
        self.assertEqual(normalize("一点二五毫克"), "1.25毫克")

    def test_numeric_tokens(self):
        self.assertEqual(numeric_tokens("咳嗽三周，加重2天"), ["3", "2"])


class TestCheckPatch(unittest.TestCase):
    def setUp(self):
        self.d = draft("患者咳嗽三周了", "这两天加重，有黄痰", "体温三十七度八")

    def test_accepts_grounded_value(self):
        p = Patch("chief_complaint", "咳嗽 3 周，加重 2 天", Source.TRANSCRIBED, ("s01", "s02"))
        self.assertEqual(check_patch(p, self.d), [])

    def test_rejects_number_not_in_transcript(self):
        # 模型把"三周"写成了"5 周"
        p = Patch("chief_complaint", "咳嗽 5 周", Source.TRANSCRIBED, ("s01",))
        reasons = check_patch(p, self.d)
        self.assertTrue(any("5" in r for r in reasons), reasons)

    def test_rejects_missing_evidence(self):
        p = Patch("diagnosis", "支气管炎", Source.TRANSCRIBED, ())
        self.assertIn("source=transcribed 但没有 evidence", check_patch(p, self.d))

    def test_rejects_nonexistent_segment(self):
        p = Patch("chief_complaint", "咳嗽 3 周", Source.TRANSCRIBED, ("s99",))
        self.assertTrue(any("不存在" in r for r in check_patch(p, self.d)))

    def test_rejects_fabricated_sentence_with_no_overlap(self):
        # 数字碰巧对得上，但整句是编的 —— 软锚拦住
        p = Patch("present_illness", "既往有高血压病史三年余", Source.TRANSCRIBED, ("s01",))
        reasons = check_patch(p, self.d)
        self.assertTrue(any("重合度" in r for r in reasons), reasons)

    def test_non_transcribed_must_not_carry_evidence(self):
        p = Patch("visit_type", "first", Source.SELECTED, ("s01",))
        self.assertTrue(any("不应携带 evidence" in r for r in check_patch(p, self.d)))

    def test_non_transcribed_without_evidence_is_fine(self):
        p = Patch("visit_type", "first", Source.SELECTED, ())
        self.assertEqual(check_patch(p, self.d), [])

    def test_source_policy_checked_before_anchoring(self):
        """错因要指向真正的问题：这个字段只能点选，不是"重合度不够"。"""
        p = Patch("visit_type", "first", Source.TRANSCRIBED, ("s01",))
        reasons = check_patch(p, self.d, allowed_sources={"selected"})
        self.assertEqual(len(reasons), 1)
        self.assertIn("不在模板允许集合", reasons[0])

    def test_verify_raises(self):
        p = Patch("chief_complaint", "咳嗽 5 周", Source.TRANSCRIBED, ("s01",))
        with self.assertRaises(EvidenceRejected):
            verify_patch(p, self.d)


if __name__ == "__main__":
    unittest.main()
