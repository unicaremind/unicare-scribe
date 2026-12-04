"""Strict runtime field contracts. Model output never chooses its own provenance."""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any


def validate_value(spec: dict, value: Any) -> None:
    kind = spec.get('type', 'text')
    if kind in ('text', 'datetime', 'enum'):
        if not isinstance(value, str) or len(value) > 12000:
            raise ValueError('字段必须是长度不超过 12000 的文本')
        if spec.get('max_chars') and len(value) > spec['max_chars']:
            raise ValueError('字段超过模板允许长度')
        if kind == 'enum' and value not in spec.get('values', []):
            raise ValueError('选项不在允许集合中')
        if kind == 'datetime' and value:
            datetime.fromisoformat(value)
    elif kind == 'object':
        if not isinstance(value, dict):
            raise ValueError('字段必须是对象')
        schema = spec.get('schema', {})
        if set(value) - set(schema):
            raise ValueError('对象包含未知子字段')
        for key, item in value.items():
            validate_value({'type': schema[key]}, item)
    elif kind.startswith('list[') and kind.endswith(']'):
        if not isinstance(value, list) or len(value) > 100:
            raise ValueError('字段必须是最多 100 项的列表')
        for item in value:
            validate_value({'type': kind[5:-1], 'schema': spec.get('schema', {})}, item)
    else:
        raise ValueError(f'不支持的字段类型: {kind}')


def confidence(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('confidence 必须是数字')
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('confidence 必须在 0 到 1 之间')
    return float(value)


def contains_system_value(value: Any) -> bool:
    if isinstance(value, dict):
        return 'name_normalized' in value or any(contains_system_value(v) for v in value.values())
    if isinstance(value, list):
        return any(contains_system_value(v) for v in value)
    return False
