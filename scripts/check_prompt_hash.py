#!/usr/bin/env python3
"""prompt 制品哈希闸（ARCHITECTURE §7）。

prompt 改了而 manifest 没改，等于悄悄换了一台机器的行为而没有版本号。
本脚本让这件事在 CI 里必然失败。

    python3 scripts/check_prompt_hash.py           # 校验，不一致则退出码 1
    python3 scripts/check_prompt_hash.py --write   # 改完 prompt 后回填 hash
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "prompts" / "manifest.json"


def sha256(p: Path) -> str:
    return "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    write = "--write" in sys.argv
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    bad: list[str] = []
    for entry in m["prompts"]:
        f = ROOT / "prompts" / entry["file"]
        if not f.exists():
            bad.append(f"缺少 prompt 文件：{entry['file']}")
            continue
        actual = sha256(f)
        if write:
            entry["sha256"] = actual
        elif entry.get("sha256") != actual:
            bad.append(
                f"{entry['id']}@{entry['version']}: manifest={entry.get('sha256') or '(空)'} "
                f"实际={actual}"
            )
    if write:
        MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("已回填 prompt hash。请把 manifest.json 一并提交。")
        return 0
    if bad:
        print("prompt 哈希与 manifest 不一致：")
        for b in bad:
            print("  -", b)
        print("\n改了 prompt 就要改版本号。若确属同一版本的笔误修正，"
              "运行 `python3 scripts/check_prompt_hash.py --write` 回填。")
        return 1
    print(f"OK：{len(m['prompts'])} 个 prompt 哈希一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
