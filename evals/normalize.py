"""评测与预览共用的归一化实现（07 §1）：字段集合与 mask 规则一律取自 profile 定义。

未显式传入 `definition` 时使用内置示例 profile（`ticket_extract`），
这样 CLI/测试等没有 DB 上下文的调用路径仍保持旧签名可用。
"""

from __future__ import annotations

from backend.profiles import (
    default_definition,
    definition_field_names,
    extra_fields as _extra_fields,
    normalize_payload as _normalize_payload,
    shifted_fields as _shifted_fields,
    value_multiset as _value_multiset,
)

FIELDS = tuple(definition_field_names(default_definition()))


def normalize_payload(obj: dict, definition: dict | None = None) -> dict:
    """对已通过 Schema 校验的输出做归一化；缺失字段按 null 处理。"""
    return _normalize_payload(obj, definition)


def extra_fields(obj: dict, definition: dict | None = None) -> list[str]:
    return _extra_fields(obj, definition)


def value_multiset(obj: dict, definition: dict | None = None) -> list:
    """按 (类型, 值) 做多重集合，用于识别「值对但填错字段」（VALUE_SHIFT）。"""
    return _value_multiset(obj, definition)


def shifted_fields(gold: dict, pred: dict, definition: dict | None = None) -> list[list[str]]:
    """返回 gold 与 pred 中取值互换的字段对，供 VALUE_SHIFT 记录错位字段对。"""
    return _shifted_fields(gold, pred, definition)
