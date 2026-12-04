"""模板解析：base + overlay（ARCHITECTURE §13.8）。

医院要能按自己的口径改模板，但**不能改掉安全性**。
两个需求的交点就是 base + overlay：

* ``templates/base/<doc_type>.<流派>/`` 由我们维护，是唯一的真源；
* ``templates/overlays/<hospital>/<doc_type>.<流派>/overlay.yaml`` 由医院维护，
  只能表达一串**受限的 op**，不能整份覆盖。

为什么不是 fork？fork 出去的模板，三个月后没人知道它和 base 差在哪，
base 修了个安全缺陷也同步不回去。overlay 是可枚举的差异，
所以"这家医院改了什么"永远是一个可以打印出来的列表（``applied_ops``）。

禁止的 op 不是"不推荐"，是解析期直接抛 :class:`TemplateResolutionError`：
医院配错了，宁可这家医院用不了，也不能让它悄悄跑起来。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any

import yaml

from .errors import TemplateResolutionError
from .models import Source

_VALID_SOURCES = {s.value for s in Source}

#: overlay 允许的全部 op。白名单，不是黑名单 —— 新 op 必须显式加进来。
ALLOWED_OPS = {
    "set_label",
    "set_required",
    "set_default",
    "add_field",
    "remove_field",
    "reorder_sections",
    "set_phrase",
}


@dataclass
class ResolvedTemplate:
    template_id: str
    version: str
    doc_type: str
    sections: list[str]
    fields: dict[str, dict[str, Any]]
    phrases: dict[str, dict[str, str]]
    locked_fields: list[str]
    overlay_id: str | None = None
    applied_ops: list[dict[str, Any]] = dc_field(default_factory=list)
    effective_hash: str = ""

    def required_fields(self) -> list[str]:
        return [k for k, v in self.fields.items() if v.get("required")]

    def source_policy(self, key: str) -> set[str]:
        if key not in self.fields:
            return set()
        spec = self.fields[key]
        return set(spec.get("source_policy") or _VALID_SOURCES)


def _load(path: Path) -> Any:
    if not path.exists():
        raise TemplateResolutionError(f"缺少模板文件：{path}")
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    return yaml.safe_load(text)


def load_base(base_dir: Path) -> ResolvedTemplate:
    manifest = _load(base_dir / "manifest.json")
    sections = _load(base_dir / "sections.yaml")["sections"]
    fields = _load(base_dir / "fields.yaml")["fields"]
    phrases = _load(base_dir / "phrases.yaml")["phrases"]

    for key, spec in fields.items():
        bad = set(spec.get("source_policy") or ()) - _VALID_SOURCES
        if bad:
            raise TemplateResolutionError(f"base 字段 {key} 的 source_policy 含未知取值 {bad}")

    unknown = [s for s in sections if s not in phrases]
    if unknown:
        raise TemplateResolutionError(f"base sections 无对应 phrases：{unknown}")

    return ResolvedTemplate(
        template_id=manifest["id"],
        version=manifest["version"],
        doc_type=manifest["doc_type"],
        sections=list(sections),
        fields=json.loads(json.dumps(fields)),   # 深拷贝，overlay 不得污染 base
        phrases=json.loads(json.dumps(phrases)),
        locked_fields=list(manifest.get("locked_fields", [])),
    )


def _check_not_locked(t: ResolvedTemplate, key: str, op: str) -> None:
    if key in t.locked_fields:
        raise TemplateResolutionError(
            f"禁止的 overlay 操作：{op} 作用于锁定字段 {key!r}。"
            f"锁定字段承载法规或安全约束（见 base manifest.locked_fields 的 reason），"
            f"医院口径差异请用 set_label 表达。"
        )


def apply_overlay(t: ResolvedTemplate, overlay: dict[str, Any]) -> ResolvedTemplate:
    # 深拷贝一份 base 字段，供末尾的"overlay 不得改变字段硬约束"复核使用。
    original = json.loads(json.dumps(t.fields))
    if 'base' in overlay and overlay['base'] != f'{t.template_id}@{t.version}':
        raise TemplateResolutionError('overlay base 与模板 ID/版本不匹配')
    t.overlay_id = overlay.get("id")
    for raw in overlay.get("ops", []):
        op = raw.get("op")
        if op not in ALLOWED_OPS:
            raise TemplateResolutionError(f"未知或禁止的 overlay op：{op!r}（允许：{sorted(ALLOWED_OPS)}）")

        if op == "set_label":
            key = raw["field"]
            if key not in t.fields:
                raise TemplateResolutionError(f"set_label 指向不存在的字段 {key!r}")
            t.fields[key]["label"] = raw["value"]

        elif op == "set_required":
            key = raw["field"]
            if key not in t.fields:
                raise TemplateResolutionError(f"set_required 指向不存在的字段 {key!r}")
            if type(raw['value']) is not bool:
                raise TemplateResolutionError('set_required.value 必须是 boolean')
            if raw["value"] is False:
                # 只准收紧，不准放松：把必填改成选填等于悄悄关掉一条质控。
                _check_not_locked(t, key, "set_required(false)")
                if t.fields[key].get("required"):
                    raise TemplateResolutionError(
                        f"禁止的 overlay 操作：把 base 必填字段 {key!r} 改为选填。"
                        f"overlay 只能收紧必填，不能放松。"
                    )
            if not isinstance(raw["value"], bool):
                raise TemplateResolutionError("required 必须是布尔值")
            t.fields[key]["required"] = raw["value"]

        elif op == "set_default":
            key = raw["field"]
            if key not in t.fields:
                raise TemplateResolutionError(f"set_default 指向不存在的字段 {key!r}")
            _check_not_locked(t, key, "set_default")
            t.fields[key]["default"] = raw["value"]

        elif op == "add_field":
            key = raw["field"]
            if key in t.fields:
                raise TemplateResolutionError(f"add_field 与已有字段重名：{key!r}")
            spec = dict(raw["spec"])
            if spec.get("requires_clinical_inference"):
                raise TemplateResolutionError(
                    f"禁止的 overlay 操作：字段 {key!r} 声明 requires_clinical_inference。"
                    f"需要临床推断才能填的字段属于 SaMD 范畴（§0.2），模板层不得引入。"
                )
            bad = set(spec.get("source_policy") or ()) - _VALID_SOURCES
            if bad:
                raise TemplateResolutionError(f"add_field {key!r} 的 source_policy 含未知取值 {bad}")
            t.fields[key] = spec

        elif op == "remove_field":
            key = raw["field"]
            if key not in t.fields:
                raise TemplateResolutionError(f"remove_field 指向不存在的字段 {key!r}")
            _check_not_locked(t, key, "remove_field")
            if t.fields[key].get("required"):
                raise TemplateResolutionError(f"不能删除必填字段 {key!r}")
            del t.fields[key]

        elif op == "reorder_sections":
            new = list(raw["value"])
            if sorted(new) != sorted(t.sections):
                raise TemplateResolutionError(
                    "reorder_sections 只能重排，不能增删。"
                    f"base={sorted(t.sections)} overlay={sorted(new)}"
                )
            t.sections = new

        elif op == "set_phrase":
            sec, key = raw["section"], raw["key"]
            if sec not in t.phrases:
                raise TemplateResolutionError(f"set_phrase 指向不存在的 section {sec!r}")
            t.phrases[sec][key] = raw["value"]

        t.applied_ops.append(raw)
    for key, spec in original.items():
        if key in t.fields:
            for constraint in ("type", "schema", "source_policy", "unit_required"):
                if spec.get(constraint) != t.fields[key].get(constraint):
                    raise TemplateResolutionError(f"overlay 不得改变 {key}.{constraint}")
    return t


def compute_hash(t: ResolvedTemplate) -> str:
    """effective_hash 覆盖解析**结果**，不是 base 版本号。

    医院改了 overlay 而 base 没动，hash 也必须变 —— 否则事后无法回答
    "这份病历是按哪套模板生成的"（§13.8.5 可追溯性）。
    """
    payload = {
        "template_id": t.template_id,
        "version": t.version,
        "doc_type": t.doc_type,
        "sections": t.sections,
        "fields": t.fields,
        "phrases": t.phrases,
        "overlay_id": t.overlay_id,
        "locked_fields": t.locked_fields,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def resolve(base_dir: Path, overlay_dir: Path | None = None) -> ResolvedTemplate:
    t = load_base(Path(base_dir))
    if overlay_dir is not None:
        t = apply_overlay(t, _load(Path(overlay_dir) / "overlay.yaml"))
    t.effective_hash = compute_hash(t)
    return t
