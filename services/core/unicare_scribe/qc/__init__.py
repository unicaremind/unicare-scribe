"""QC 规则集。import 本包即完成规则注册。"""

from .engine import Finding, QCContext, Severity, is_blocked, registry, rule, run_qc
from . import rules as _rules  # noqa: F401  —— 副作用：注册规则

__all__ = ["Finding", "QCContext", "Severity", "is_blocked", "registry", "rule", "run_qc"]
