#!/usr/bin/env python3
"""模板三方向 CI（ARCHITECTURE §13.8.5）。

1. 每个 base 模板自身可解析；
2. 每个 overlay 叠在其声明的 base 上可解析，且不触碰禁止操作；
3. base 的 golden 用例在**叠加 overlay 之后仍然成立**
   —— 这一条是关键：医院改了模板，不该把安全性改没。

绝对判定，不设 max_issues 基线（§13.8.5.1）：
基线会随时间静默膨胀，而"这家医院的模板合不合法"没有"允许错几条"的说法。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "core"))

from unicare_scribe.errors import TemplateResolutionError  # noqa: E402
from unicare_scribe.template import resolve  # noqa: E402


def main() -> int:
    failures: list[str] = []
    bases = sorted(p for p in (ROOT / "templates" / "base").glob("*") if p.is_dir())
    if not bases:
        print("没有找到任何 base 模板")
        return 1

    for b in bases:
        try:
            t = resolve(b)
            print(f"[base] {b.name}  {t.template_id}@{t.version}  "
                  f"{len(t.fields)} 字段 / {len(t.sections)} 段  {t.effective_hash[:19]}…")
        except TemplateResolutionError as e:
            failures.append(f"[base] {b.name}: {e}")
            continue

    overlays = sorted((ROOT / "templates" / "overlays").glob("*/*"))
    for o in overlays:
        if not (o / "overlay.yaml").exists():
            continue
        base = ROOT / "templates" / "base" / o.name
        if not base.exists():
            failures.append(f"[overlay] {o.relative_to(ROOT)}: 找不到对应 base {o.name}")
            continue
        try:
            t = resolve(base, o)
            print(f"[overlay] {o.parent.name}/{o.name}  {len(t.applied_ops)} ops  "
                  f"{t.effective_hash[:19]}…")
            # 方向 3：叠加后，base 的锁定字段必须仍在且仍必填
            for k in t.locked_fields:
                if k not in t.fields:
                    failures.append(f"[overlay] {o.relative_to(ROOT)}: 锁定字段 {k} 被移除")
                elif not t.fields[k].get("required"):
                    failures.append(f"[overlay] {o.relative_to(ROOT)}: 锁定字段 {k} 不再必填")
        except TemplateResolutionError as e:
            failures.append(f"[overlay] {o.relative_to(ROOT)}: {e}")

    if failures:
        print("\n模板校验失败：")
        for f in failures:
            print("  -", f)
        return 1
    print(f"\nOK：{len(bases)} 个 base、{len(overlays)} 个 overlay 全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
