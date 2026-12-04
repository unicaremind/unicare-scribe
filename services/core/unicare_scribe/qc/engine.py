"""QC 引擎（ARCHITECTURE §4.5）。

规则是纯函数：``(ctx) -> Iterable[Finding]``。没有隐式顺序，没有共享可变状态，
所以任何一条规则都能单独跑、单独测、单独关。

严重度只有三档，含义是**处置方式**而不是"有多严重"：

* ``BLOCKING`` —— 草稿不出。医生看不到半成品，也就不会在半成品上签字。
* ``WARNING``  —— 草稿照出，但对应字段高亮，要医生确认。
* ``INFO``     —— 只进审计，不打扰医生。

烦扰度是这套东西的真实成败点（§16.1.1）：
每多一条 BLOCKING，就多一次"医生被拦住重说一遍"。
所以新增 BLOCKING 规则要有明确理由，默认落在 WARNING。
"""

from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from enum import Enum
from typing import Any, Callable, Iterable

from ..models import DocumentDraft


class Severity(str, Enum):
    BLOCKING = "blocking"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: Severity
    message: str
    field: str | None = None
    hint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "message": self.message,
            "field": self.field,
            "hint": self.hint,
        }


@dataclass
class QCContext:
    draft: DocumentDraft
    template: Any = None          # ResolvedTemplate；允许为 None 以便只跑与模板无关的规则
    body: str | None = None
    config: dict[str, Any] = dc_field(default_factory=dict)


Rule = Callable[[QCContext], Iterable[Finding]]

_REGISTRY: dict[str, Rule] = {}
HARD_RULES = frozenset({"unsupported_clinical_statement", "source_policy_violation",
                        "required_field_missing", "diagnosis_primary_empty", "fabrication"})


def rule(rule_id: str) -> Callable[[Rule], Rule]:
    def deco(fn: Rule) -> Rule:
        if rule_id in _REGISTRY:
            raise ValueError(f"规则 id 重复：{rule_id}")
        _REGISTRY[rule_id] = fn
        fn.rule_id = rule_id  # type: ignore[attr-defined]
        return fn

    return deco


def registry() -> dict[str, Rule]:
    return dict(_REGISTRY)


def run_qc(ctx: QCContext, *, disabled: Iterable[str] = ()) -> list[Finding]:
    """跑全部已注册规则。

    一条规则抛异常不会吃掉其他规则的结果 —— 但也**不会被静默**：
    它自己变成一条 BLOCKING。QC 坏了而草稿照出，是最坏的一种失败。
    """
    off = set(disabled)
    if off & HARD_RULES:
        raise ValueError("不可关闭硬约束规则：" + ",".join(sorted(off & HARD_RULES)))
    out: list[Finding] = []
    for rid, fn in _REGISTRY.items():
        if rid in off:
            continue
        try:
            out.extend(fn(ctx))
        except Exception as exc:  # noqa: BLE001
            out.append(Finding(
                rule_id=rid,
                severity=Severity.BLOCKING,
                message=f"QC 规则执行失败：{type(exc).__name__}: {exc}",
                hint="规则本身出错时按不通过处理，不得默认放行。",
            ))
    order = {Severity.BLOCKING: 0, Severity.WARNING: 1, Severity.INFO: 2}
    return sorted(out, key=lambda f: (order[f.severity], f.rule_id, f.field or ""))


def is_blocked(findings: Iterable[Finding]) -> bool:
    return any(f.severity is Severity.BLOCKING for f in findings)
