from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402
from helpers import draft, f  # noqa: E402

from unicare_scribe.composer_guard import assert_no_fabrication, scan_body  # noqa: E402
from unicare_scribe.errors import FabricationDetected  # noqa: E402


def med_draft():
    d = draft("咳嗽三周，给了阿莫西林0.5克一天三次，吃七天")
    d.draft_state["chief_complaint"] = f("咳嗽 3 周", evidence=["s01"])
    d.draft_state["medications"] = f(
        [{"name_as_spoken": "阿莫西林", "name_normalized": "阿莫西林胶囊",
          "dose": "0.5g", "frequency": "每日3次", "duration": "7天"}],
        evidence=["s01"],
    )
    return d


class TestScanBody(unittest.TestCase):
    def test_clean_body_passes(self):
        d = med_draft()
        body = "主诉：咳嗽 3 周。处置：阿莫西林胶囊 0.5g 每日3次，7天。"
        self.assertEqual(scan_body(body, d), [])

    def test_invented_duration_is_caught(self):
        d = med_draft()
        body = "主诉：咳嗽 3 周。处置：阿莫西林胶囊 0.5g 每日3次，14天。"
        v = scan_body(body, d)
        kinds = [x.kind for x in v]
        # 两层同时命中：集合层看见"14 不在 draft_state"，
        # 关系层看见"该药名下少了 7天"。两层说的是同一件事的两个侧面。
        self.assertIn("number", kinds)
        self.assertIn("relation", kinds)
        self.assertEqual([x.token for x in v if x.kind == "number"], ["14"])

    def test_invented_drug_is_caught(self):
        d = med_draft()
        body = "处置：阿莫西林胶囊 0.5g 每日3次，7天；加用氨溴索 30 毫克。"
        kinds = {x.kind for x in scan_body(body, d)}
        self.assertIn("drug", kinds)

    def test_template_numbers_are_allowed(self):
        d = med_draft()
        body = "主诉：咳嗽 3 周。复诊时间：2026 年。"
        self.assertEqual(scan_body(body, d, template_numbers=["2026"]), [])

    def test_symptom_before_number_is_not_a_drug(self):
        """回归：早期启发式把"咳嗽 3 周"里的"咳嗽"判成药名。

        药名的判据必须是"后面跟着剂量单位"，不是"后面跟着数字"。
        """
        d = med_draft()
        for body in ("主诉：咳嗽 3 周。", "现病史：发热 2 天，咳痰 5 次。", "查体：双肺可闻及干啰音。"):
            self.assertEqual([x for x in scan_body(body, d) if x.kind == "drug"], [],
                             f"误判药名：{body}")

class TestAssert(unittest.TestCase):
    def test_assert_raises(self):
        d = med_draft()
        with self.assertRaises(FabricationDetected):
            assert_no_fabrication("处置：阿莫西林胶囊 0.5g，吃 30 天。", d)

    def test_duplicate_drug_names_and_day_unit_alias(self):
        d = draft("阿莫西林 0.25g 3日；阿莫西林 0.5g 7天")
        d.draft_state["medications"] = f([
            {"item_id": "m1", "name_as_spoken": "阿莫西林", "dose": "0.25g", "duration": "3日"},
            {"item_id": "m2", "name_as_spoken": "阿莫西林", "dose": "0.5g", "duration": "7天"},
        ], evidence=["s01"])
        body = "处置：阿莫西林 0.25g 连服 3 天；阿莫西林 0.5g 连服 7 天。"
        self.assertEqual(scan_body(body, d), [])
        swapped = "处置：阿莫西林 0.5g 连服 3 天；阿莫西林 0.25g 连服 7 天。"
        self.assertTrue(any(v.kind == "relation" for v in scan_body(swapped, d)))


if __name__ == "__main__":
    unittest.main()
