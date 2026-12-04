#!/usr/bin/env python3
"""独立性闸：本仓运行时不得触达 UnicareOS（ARCHITECTURE §13.9）。

判据不是"它是不是一个库"，而是 **import 闭包是否触达 kernel.***。
这条判据来自一次踩空：`unicare_sdk.data.multi_tenant.*` 看起来是可移植的
多租户库，实测 6 个文件全部 `import kernel.data_plane.*` ——
引入它就会把整棵 kernel 树传递性拖进来
（见 unicare-os `claude/finding-SDK反向导入kernel-146文件387处.md`）。

所以本仓只允许依赖 `unicare_kernel`（纯契约，实测干净），
禁止 `unicare_sdk` 的任何子树，禁止 `kernel.*`。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN = ROOT / "services"

FORBIDDEN_PREFIXES = ("kernel.", "unicare_sdk.")
FORBIDDEN_EXACT = {"kernel", "unicare_sdk"}
ALLOWED = ("unicare_kernel",)   # 纯契约包，允许


def module_names(tree: ast.AST) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(a.name, node.lineno) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                out.append((node.module, node.lineno))
    return out


def main() -> int:
    violations: list[str] = []
    files = sorted(SCAN.rglob("*.py"))
    for f in files:
        if "__pycache__" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError as e:
            violations.append(f"{f.relative_to(ROOT)}:{e.lineno}: 语法错误 {e.msg}")
            continue
        for name, lineno in module_names(tree):
            if name in FORBIDDEN_EXACT or name.startswith(FORBIDDEN_PREFIXES):
                violations.append(f"{f.relative_to(ROOT)}:{lineno}: 禁止的 import {name!r}")

    if violations:
        print("独立性闸失败 —— 本仓运行时必须对 UnicareOS 零依赖：")
        for v in violations:
            print("  -", v)
        print(f"\n允许的跨仓依赖仅有：{', '.join(ALLOWED)}")
        return 1
    print(f"OK：扫描 {len(files)} 个文件，无 kernel.* / unicare_sdk.* 依赖。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
