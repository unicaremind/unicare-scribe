"""领域错误。"""


class ScribeError(Exception):
    """本包所有错误的基类。"""


class EvidenceRejected(ScribeError):
    """patch 的 evidence 锚定校验未通过（§4.3）。"""


class FabricationDetected(ScribeError):
    """Composer 正文出现 draft_state 中不存在的事实 token（§4.4）。

    这是不可降级失败之一（§9.3 第 3 条）。
    """


class TemplateResolutionError(ScribeError):
    """base + overlay 解析失败，或 overlay 触碰了禁止操作（§13.8.3）。"""


class NonDegradable(ScribeError):
    """§9.3 不可降级失败。降级可以牺牲体验，不能牺牲正确性。"""
