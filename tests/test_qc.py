from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402
from helpers import draft, f  # noqa: E402

from unicare_scribe.models import Source  # noqa: E402
from unicare_scribe.qc import QCContext, Severity, is_blocked, registry, run_qc  # noqa: E402
from unicare_scribe.template import resolve  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "templates" / "base" / "outpatient_note.western_medicine"


def full_draft():
    d = draft("咳嗽三周，这两天加重，有黄痰。查体双肺呼吸音粗。诊断急性支气管炎。"
              "给阿莫西林0.5克一天三次吃七天。")
    d.visit_type = "first"
    d.draft_state.update({
        "chief_complaint": f("咳嗽 3 周，加重 2 天", evidence=["s01"]),
        "present_illness": f("咳嗽 3 周，近 2 天加重，咳黄痰", evidence=["s01"]),
        "physical_exam": f("双肺呼吸音粗", evidence=["s01"]),
        "diagnosis": f({"primary": "急性支气管炎", "others": []}, evidence=["s01"]),
        "plan": f("阿莫西林 0.5g 每日3次 7天", evidence=["s01"]),
        "medications": f([{"name_as_spoken": "阿莫西林", "name_normalized": "阿莫西林胶囊",
                           "dose": "0.5g", "frequency": "每日3次", "duration": "7天"}],
                         evidence=["s01"]),
        "visit_type": f("first", source=Source.SELECTED),
        "visit_date": f("2026-09-12", source=Source.TEMPLATE_DEFAULT),
        "department": f("呼吸内科", source=Source.TEMPLATE_DEFAULT),
        "doctor_signature": f("张三", source=Source.TEMPLATE_DEFAULT),
    })
    return d


def ctx(d, body=None):
    return QCContext(draft=d, template=resolve(BASE), body=body,
                     config={"template_numbers": ["2026", "09", "12", "3"]})


class TestClean(unittest.TestCase):
    def test_clean_draft_has_no_blocking(self):
        findings = run_qc(ctx(full_draft()))
        self.assertFalse(is_blocked(findings), [x.as_dict() for x in findings])


class TestBlocking(unittest.TestCase):
    def test_unsupported_clinical_statement(self):
        d = full_draft()
        d.draft_state["present_illness"] = f("既往高血压病史 10 年", evidence=[])
        ids = {x.rule_id for x in run_qc(ctx(d)) if x.severity is Severity.BLOCKING}
        self.assertIn("unsupported_clinical_statement", ids)

    def test_required_field_missing(self):
        d = full_draft()
        d.draft_state["physical_exam"] = f("", evidence=["s01"])
        ids = {(x.rule_id, x.field) for x in run_qc(ctx(d))}
        self.assertIn(("required_field_missing", "physical_exam"), ids)

    def test_diagnosis_primary_empty(self):
        d = full_draft()
        d.draft_state["diagnosis"] = f({"primary": "", "others": []}, evidence=["s01"])
        ids = {x.rule_id for x in run_qc(ctx(d))}
        self.assertIn("diagnosis_primary_empty", ids)

    def test_source_policy_violation(self):
        d = full_draft()
        # 抽取器越界去猜了初诊/复诊
        d.draft_state["visit_type"] = f("first", source=Source.TRANSCRIBED, evidence=["s01"])
        ids = {x.rule_id for x in run_qc(ctx(d))}
        self.assertIn("source_policy_violation", ids)

    def test_fabrication_in_body(self):
        d = full_draft()
        body = "处置：阿莫西林胶囊 0.5g 每日3次，14天。"
        ids = {x.rule_id for x in run_qc(ctx(d, body))}
        self.assertIn("fabrication", ids)


class TestWarning(unittest.TestCase):
    def test_drug_name_unnormalized(self):
        d = full_draft()
        d.draft_state["medications"].value[0]["name_normalized"] = ""
        got = [x for x in run_qc(ctx(d)) if x.rule_id == "drug_name_unnormalized"]
        self.assertEqual(len(got), 1)
        self.assertIs(got[0].severity, Severity.WARNING)

    def test_pending_results_without_followup(self):
        d = full_draft()
        d.draft_state["examinations"] = f(["胸片"], evidence=["s01"])
        ids = {x.rule_id for x in run_qc(ctx(d, "处置：阿莫西林 0.5g 每日3次 7天。"))}
        self.assertIn("pending_results_without_followup", ids)

        d.draft_state["plan"].value += "。结果回报后复诊。"
        ids2 = {x.rule_id for x in run_qc(ctx(d, "处置：阿莫西林 0.5g 每日3次 7天。结果回报后复诊。"))}
        self.assertNotIn("pending_results_without_followup", ids2)

    def test_low_confidence_unconfirmed(self):
        d = full_draft()
        d.draft_state["physical_exam"].confidence = 0.4
        ids = {x.rule_id for x in run_qc(ctx(d))}
        self.assertIn("low_confidence_unconfirmed", ids)

    def test_previous_plan_not_addressed(self):
        d = full_draft()
        d.visit_type = "follow_up"
        d.previous_plan = {"medications": "孟鲁司特钠 10mg 每晚一次"}
        ids = {x.rule_id for x in run_qc(ctx(d))}
        self.assertIn("previous_plan_not_addressed", ids)


class TestTemplateClinicalDefault(unittest.TestCase):
    """对账 #2：模板不得提供临床默认值 —— 这条规则盯的是我们自己。"""

    def test_base_template_is_clean(self):
        findings = run_qc(ctx(full_draft()))
        offenders = [f.field for f in findings if f.rule_id == "template_clinical_default"]
        self.assertEqual(offenders, [], f"base 模板骨架里还有临床断言：{offenders}")

    def test_catches_a_reintroduced_default(self):
        """有人把"既往史：无特殊。"加回模板 —— 必须 BLOCKING。"""
        from unicare_scribe.qc import Severity
        d = full_draft()
        c = ctx(d)
        c.template.phrases["past_history"]["none"] = "既往史：无特殊。"
        got = [f for f in run_qc(c) if f.rule_id == "template_clinical_default"]
        self.assertEqual(len(got), 1)
        self.assertIs(got[0].severity, Severity.BLOCKING)
        self.assertIn("无特殊", got[0].message)

    def test_catches_every_marker_shape(self):
        from unicare_scribe.qc.rules import CLINICAL_ASSERTION_MARKERS
        for marker in CLINICAL_ASSERTION_MARKERS:
            with self.subTest(marker=marker):
                c = ctx(full_draft())
                c.template.phrases["plan"]["probe"] = f"处置：{marker}。"
                ids = {f.rule_id for f in run_qc(c)}
                self.assertIn("template_clinical_default", ids, f"漏掉断言词：{marker}")

    def test_grammar_skeleton_is_not_flagged(self):
        """纯语法骨架不得误报 —— 否则这条规则会被当噪声关掉。"""
        c = ctx(full_draft())
        c.template.phrases["plan"]["probe"] = "处置：{plan}"
        ids = {f.rule_id for f in run_qc(c)}
        self.assertNotIn("template_clinical_default", ids)


class TestEngine(unittest.TestCase):
    def test_rule_failure_becomes_blocking_not_silence(self):
        """QC 规则自己崩了，必须按不通过处理 —— 静默放行是最坏的失败。"""
        d = full_draft()
        c = ctx(d)
        c.template = object()   # 让依赖模板的规则炸掉
        findings = run_qc(c)
        self.assertTrue(is_blocked(findings))

    def test_disabled_rule_is_skipped(self):
        d = full_draft()
        d.draft_state["diagnosis"] = f({"primary": ""}, evidence=["s01"])
        with self.assertRaises(ValueError):
            run_qc(ctx(d), disabled=["diagnosis_primary_empty"])
        ids = {x.rule_id for x in run_qc(ctx(d), disabled=["drug_name_unnormalized"])}
        self.assertNotIn("drug_name_unnormalized", ids)

    def test_no_rule_references_clinical_knowledge(self):
        """守住红线：规则源码里不得出现药名/适应证类词表（§4.6.3.1）。"""
        src = (ROOT / "services" / "core" / "unicare_scribe" / "qc" / "rules.py").read_text(
            encoding="utf-8")
        body = src.split("DEFAULT_FOLLOW_UP_MARKERS")[1]
        for banned in ("适应证", "禁忌", "相互作用", "剂量上限"):
            self.assertNotIn(banned, body, f"规则实现中不应出现临床知识：{banned}")


if __name__ == "__main__":
    unittest.main()
