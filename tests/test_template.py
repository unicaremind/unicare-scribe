from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402

import yaml  # noqa: E402

from unicare_scribe.errors import TemplateResolutionError  # noqa: E402
from unicare_scribe.template import apply_overlay, load_base, resolve  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "templates" / "base" / "outpatient_note.western_medicine"
OVERLAY = ROOT / "templates" / "overlays" / "example-hospital" / "outpatient_note.western_medicine"


class TestBase(unittest.TestCase):
    def test_base_resolves(self):
        t = resolve(BASE)
        self.assertEqual(t.doc_type, "outpatient_note")
        self.assertTrue(t.effective_hash.startswith("sha256:"))
        for k in ("chief_complaint", "present_illness", "physical_exam", "diagnosis", "plan"):
            self.assertIn(k, t.required_fields(), f"{k} 应为必填（《病历书写基本规范》第八条）")

    def test_visit_type_is_select_only(self):
        t = resolve(BASE)
        self.assertEqual(t.source_policy("visit_type"), {"selected"})


class TestOverlay(unittest.TestCase):
    def test_example_overlay_applies(self):
        t = resolve(BASE, OVERLAY)
        self.assertEqual(t.fields["plan"]["label"], "诊疗意见")
        self.assertTrue(t.fields["past_history"]["required"])
        self.assertIn("smoking_history", t.fields)
        self.assertLess(t.sections.index("diagnosis"), t.sections.index("physical_exam"))
        self.assertNotEqual(t.effective_hash, resolve(BASE).effective_hash)

    def _apply(self, ops):
        return apply_overlay(load_base(BASE), {"id": "t", "ops": ops})

    def test_cannot_remove_locked_field(self):
        with self.assertRaises(TemplateResolutionError):
            self._apply([{"op": "remove_field", "field": "diagnosis"}])

    def test_cannot_relax_required(self):
        with self.assertRaises(TemplateResolutionError):
            self._apply([{"op": "set_required", "field": "chief_complaint", "value": False}])

    def test_cannot_add_clinical_inference_field(self):
        with self.assertRaises(TemplateResolutionError):
            self._apply([{"op": "add_field", "field": "drug_interaction",
                          "spec": {"label": "药物相互作用", "requires_clinical_inference": True}}])

    def test_unknown_op_rejected(self):
        with self.assertRaises(TemplateResolutionError):
            self._apply([{"op": "replace_everything", "value": {}}])

    def test_reorder_cannot_add_or_drop(self):
        with self.assertRaises(TemplateResolutionError):
            self._apply([{"op": "reorder_sections", "value": ["chief_complaint"]}])

    def test_overlay_does_not_mutate_base(self):
        self._apply([{"op": "set_label", "field": "plan", "value": "X"}])
        self.assertEqual(load_base(BASE).fields["plan"]["label"], "处置")

    def test_documented_forbidden_ops_really_fail(self):
        """overlay.yaml 注释里说"会被拒绝"的那几条，必须真的被拒绝。"""
        text = (OVERLAY / "overlay.yaml").read_text(encoding="utf-8")
        self.assertIn("remove_field", text)   # 注释存在
        for ops in (
            [{"op": "remove_field", "field": "diagnosis"}],
            [{"op": "set_required", "field": "chief_complaint", "value": False}],
            [{"op": "add_field", "field": "drug_interaction",
              "spec": {"requires_clinical_inference": True}}],
        ):
            with self.assertRaises(TemplateResolutionError):
                self._apply(ops)

    def test_overlay_yaml_is_valid_yaml(self):
        yaml.safe_load((OVERLAY / "overlay.yaml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
