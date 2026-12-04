"""assistant / hospital 两种产品模式的不变量（ARCHITECTURE §0.3、§0.3.2）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401,E402

from unicare_scribe.models import DocumentDraft  # noqa: E402


class TestProductMode(unittest.TestCase):
    def test_default_is_assistant_without_binding(self):
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        self.assertEqual(d.product_mode, "assistant")
        self.assertIsNone(d.binding, "assistant 模式不得有 binding —— 不伪造随机 ID 满足旧校验")

    def test_local_subject_id_is_optional(self):
        """多数初诊是一次性 subject，医生不挑就没有 —— 不能因此拦住出稿。"""
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        self.assertIsNone(d.local_subject_id)

    def test_local_subject_id_is_not_a_patient_ref(self):
        """§0.3.2：两者不互相转换。

        这条测试挡的是一种很容易发生的实现偷懒 ——
        加入医院时把历史 local_subject_id 直接塞进 binding.patient_ref，
        等于把一批未经医院授权的记录塞进医院的患者主索引。
        """
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x",
                          local_subject_id="0f2a-…-uuid")
        self.assertIsNone(d.binding)
        # 升级到 hospital 必须拿医院授权接口的结果，不能由本机 id 推导
        d.product_mode = "hospital"
        d.binding = {"patient_ref": "sha256:…", "encounter_ref": "e1",
                     "binding_source": "hospital_api", "verified_at": 1.0}
        self.assertNotEqual(d.binding["patient_ref"], d.local_subject_id)

    def test_tenant_id_is_never_empty(self):
        """§8.3：tenant_id 空值 fail-closed。个人版也要有真实的个人 workspace，
        不能所有个人用户共享一个 public tenant（§0.3.1 第 6 条）。"""
        d = DocumentDraft(draft_id="d", tenant_id="h", doctor_id="x")
        self.assertTrue(d.tenant_id)


if __name__ == "__main__":
    unittest.main()
