"""Golden 用例：模板 + 确定性核心的端到端回归（ARCHITECTURE §13.8.5）。

Golden 放在模板目录下（``templates/base/<模板>/tests/golden/``）而不是 tests/ 下，
因为它们是**模板的**契约：模板改了，golden 必须一起改，改了就会在 review 里被看见。

每个用例都在 base 与 base+overlay 两种解析结果上各跑一遍。
第二遍是重点：医院改了模板，不该把安全性改没。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402

from unicare_scribe.evidence import Patch, check_patch  # noqa: E402
from unicare_scribe.models import DocumentDraft, Field, Segment, Source  # noqa: E402
from unicare_scribe.qc import QCContext, Severity, run_qc  # noqa: E402
from unicare_scribe.template import resolve  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "templates" / "base" / "outpatient_note.western_medicine"
OVERLAY = ROOT / "templates" / "overlays" / "example-hospital" / "outpatient_note.western_medicine"
GOLDEN = sorted((BASE / "tests" / "golden").glob("*.json"))


def build(case: dict, tmpl) -> tuple[DocumentDraft, list[str]]:
    """把 golden 用例跑成一份 draft，返回 (draft, 被拒字段名)。"""
    d = DocumentDraft(draft_id="g", tenant_id="h1", doctor_id="doc1",
                      visit_type=case.get("visit_type", "first"))
    for i, text in enumerate(case["segments"], start=1):
        d.segments.append(Segment(seq=i, t0=float(i), t1=float(i) + 1,
                                  text=text, confidence=0.95))

    rejected: list[str] = []
    for raw in case["patches"]:
        p = Patch(field=raw["field"], value=raw["value"],
                  source=Source(raw["source"]),
                  evidence=tuple(raw.get("evidence", ())),
                  confidence=raw.get("confidence"))
        if check_patch(p, d, allowed_sources=tmpl.source_policy(p.field)):
            rejected.append(p.field)
            continue      # 被拒即丢弃，不降级写入
        d.draft_state[p.field] = Field(value=p.value, source=p.source,
                                       evidence=list(p.evidence),
                                       confidence=p.confidence)

    # 药品字典后填：这一步发生在 evidence 锚定**之后**，
    # 因为 name_normalized 不来自口述，不该参与锚定。
    lexicon = case.get("drug_dictionary", {})
    med = d.draft_state.get("medications")
    if med is not None and isinstance(med.value, list):
        for item in med.value:
            if isinstance(item, dict):
                item["name_normalized"] = lexicon.get(item.get("name_as_spoken", ""), "")
    return d, rejected


class TestGolden(unittest.TestCase):
    def test_has_cases(self):
        self.assertTrue(GOLDEN, "模板必须带 golden 用例")

    def test_cases(self):
        for path in GOLDEN:
            case = json.loads(path.read_text(encoding="utf-8"))
            variants = [("base", resolve(BASE))]
            variants += [(str(o.parent.name), resolve(BASE, o))
                         for o in sorted((ROOT / "templates/overlays").glob("*/" + BASE.name))
                         if (o / "overlay.yaml").exists()]
            for label, tmpl in variants:
                with self.subTest(case=path.name, template=label):
                    d, rejected = build(case, tmpl)

                    self.assertEqual(sorted(rejected), sorted(case["expect_rejected"]),
                                     f"{case['name']}：evidence 校验的接受/拒绝集合与预期不符")

                    ctx = QCContext(draft=d, template=tmpl, body=case.get("body"),
                                    config=case.get("config", {}))
                    findings = run_qc(ctx)
                    blocking = {f.rule_id for f in findings if f.severity is Severity.BLOCKING}
                    warning = {f.rule_id for f in findings if f.severity is Severity.WARNING}

                    self.assertEqual(blocking, set(case["expect_blocking"]),
                                     f"{case['name']}：BLOCKING 规则集合与预期不符 "
                                     f"（实际 {sorted(blocking)}）")
                    self.assertTrue(set(case["expect_warning"]) <= warning,
                                    f"{case['name']}：预期的 WARNING 缺失 "
                                    f"（实际 {sorted(warning)}）")


if __name__ == "__main__":
    unittest.main()
